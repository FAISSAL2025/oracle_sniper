
import os
import sys
import time
import traceback

import oci
from oci.exceptions import ServiceError


# ============================================================
# FIXED CONFIGURATION — ORACLE ALWAYS FREE A1
# ============================================================

SHAPE = "VM.Standard.A1.Flex"
OCPUS = 2
MEMORY_GB = 12

DISPLAY_NAME = "free-arm-server"
BOOT_VOLUME_GB = 100

OS_NAME = "Canonical Ubuntu"
OS_VERSION = "24.04"

DEFAULT_REGION = "eu-frankfurt-1"

RETRY_INTERVAL = 60
RATE_LIMIT_WAIT = 180
RUN_MINUTES = 25

NO_RETRY = oci.retry.NoneRetryStrategy()


# ============================================================
# ENVIRONMENT
# ============================================================

def env(name, default=None, required=False):
    value = os.environ.get(name, default)

    if required and not value:
        raise RuntimeError(f"Missing required setting: {name}")

    return value


def github_output(key, value):
    path = os.environ.get("GITHUB_OUTPUT")

    if path:
        with open(path, "a", encoding="utf-8") as file:
            file.write(f"{key}={value}\n")


def stop(message):
    print(f"\nERROR: {message}")
    github_output("done", "false")
    sys.exit(1)


# ============================================================
# OCI AUTHENTICATION
# ============================================================

def create_clients():

    tenancy = env("OCI_TENANCY_OCID", required=True)

    config = {
        "user": env("OCI_USER_OCID", required=True),
        "tenancy": tenancy,
        "fingerprint": env("OCI_FINGERPRINT", required=True),
        "key_content": env("OCI_PRIVATE_KEY", required=True),
        "region": env("OCI_REGION", DEFAULT_REGION),
    }

    passphrase = env("OCI_KEY_PASSPHRASE")

    if passphrase:
        config["pass_phrase"] = passphrase

    oci.config.validate_config(config)

    signer = oci.signer.Signer(
        tenancy=tenancy,
        user=config["user"],
        fingerprint=config["fingerprint"],
        private_key_content=config["key_content"],
        pass_phrase=passphrase,
    )

    identity = oci.identity.IdentityClient(
        config,
        signer=signer,
        retry_strategy=NO_RETRY,
    )

    compute = oci.core.ComputeClient(
        config,
        signer=signer,
        retry_strategy=NO_RETRY,
    )

    network = oci.core.VirtualNetworkClient(
        config,
        signer=signer,
        retry_strategy=NO_RETRY,
    )

    return tenancy, identity, compute, network


# ============================================================
# DISCOVER AVAILABILITY DOMAIN
# ============================================================

def get_availability_domain(identity, tenancy):

    domains = identity.list_availability_domains(
        compartment_id=tenancy
    ).data

    if not domains:
        raise RuntimeError("No availability domain found.")

    print(f"Availability Domain: {domains[0].name}")

    return domains[0].name


# ============================================================
# FIND PUBLIC SUBNET
# ============================================================

def get_public_subnet(network, compartment):

    subnets = oci.pagination.list_call_get_all_results(
        network.list_subnets,
        compartment_id=compartment,
    ).data

    public_subnets = [
        subnet for subnet in subnets
        if subnet.lifecycle_state == "AVAILABLE"
        and subnet.prohibit_public_ip_on_vnic is False
    ]

    if not public_subnets:
        raise RuntimeError(
            "No available public subnet found. "
            "Check the VCN and public subnet in Oracle Cloud."
        )

    subnet = public_subnets[0]

    print(f"Public subnet found: {subnet.display_name}")
    print(f"Subnet OCID: {subnet.id}")

    return subnet.id


# ============================================================
# FIND UBUNTU 24.04 IMAGE
# ============================================================

def get_ubuntu_image(compute, compartment):

    images = oci.pagination.list_call_get_all_results(
        compute.list_images,
        compartment_id=compartment,
        operating_system=OS_NAME,
        operating_system_version=OS_VERSION,
        shape=SHAPE,
        sort_by="TIMECREATED",
        sort_order="DESC",
    ).data

    available = [
        image for image in images
        if image.lifecycle_state == "AVAILABLE"
    ]

    if not available:
        raise RuntimeError(
            "No compatible Ubuntu 24.04 image found for A1 Flex."
        )

    image = available[0]

    print(f"Ubuntu image: {image.display_name}")
    print(f"Image OCID: {image.id}")

    return image.id


# ============================================================
# CHECK EXISTING INSTANCE
# ============================================================

def find_existing_instance(compute, compartment):

    instances = oci.pagination.list_call_get_all_results(
        compute.list_instances,
        compartment_id=compartment,
        display_name=DISPLAY_NAME,
    ).data

    active_states = (
        "PROVISIONING",
        "STARTING",
        "RUNNING",
        "STOPPING",
        "STOPPED",
    )

    for instance in instances:

        if instance.lifecycle_state not in active_states:
            continue

        print(f"Existing instance found: {instance.id}")
        print(f"State: {instance.lifecycle_state}")

        config = instance.shape_config

        correct = (
            instance.shape == SHAPE
            and config is not None
            and config.ocpus == OCPUS
            and config.memory_in_gbs == MEMORY_GB
        )

        if not correct:
            raise RuntimeError(
                "An instance with the target name already exists "
                "but its specifications are not 2 OCPU / 12 GB. "
                "Check it manually in Oracle Cloud before continuing."
            )

        return instance

    return None


# ============================================================
# LAUNCH INSTANCE
# ============================================================

def launch_instance(
    compute,
    compartment,
    availability_domain,
    subnet_id,
    image_id,
    ssh_public_key,
):

    details = oci.core.models.LaunchInstanceDetails(

        availability_domain=availability_domain,

        compartment_id=compartment,

        display_name=DISPLAY_NAME,

        shape=SHAPE,

        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=OCPUS,
            memory_in_gbs=MEMORY_GB,
        ),

        source_details=oci.core.models.InstanceSourceViaImageDetails(
            source_type="image",
            image_id=image_id,
            boot_volume_size_in_gbs=BOOT_VOLUME_GB,
        ),

        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=subnet_id,
            assign_public_ip=True,
        ),

        metadata={
            "ssh_authorized_keys": ssh_public_key,
        },
    )

    response = compute.launch_instance(
        details,
        retry_strategy=NO_RETRY,
    )

    return response.data


# ============================================================
# WAIT FOR INSTANCE
# ============================================================

def wait_until_running(compute, instance_id, deadline):

    while time.time() < deadline:

        instance = compute.get_instance(instance_id).data

        state = instance.lifecycle_state

        print(f"Instance state: {state}")

        if state == "RUNNING":
            print("\nSUCCESS: Instance is RUNNING.")
            print(f"Instance OCID: {instance.id}")
            return True

        if state in ("TERMINATED", "TERMINATING"):
            raise RuntimeError(
                f"Instance entered unexpected state: {state}"
            )

        time.sleep(20)

    return False


# ============================================================
# CAPACITY ERROR DETECTION
# ============================================================

def is_capacity_error(error):

    message = str(error).lower()

    phrases = (
        "out of host capacity",
        "out of capacity",
        "capacity is unavailable",
        "insufficient capacity",
        "host capacity",
    )

    return any(phrase in message for phrase in phrases)


# ============================================================
# MAIN
# ============================================================

def main():

    print("=" * 55)
    print("ORACLE A1 ALWAYS FREE — 2 OCPU / 12 GB")
    print("=" * 55)

    github_output("done", "false")

    tenancy, identity, compute, network = create_clients()

    compartment = env(
        "OCI_COMPARTMENT_OCID",
        tenancy,
    )

    ssh_public_key = env(
        "SSH_PUBLIC_KEY",
        required=True,
    ).strip()

    if not ssh_public_key.startswith(("ssh-", "ecdsa-")):
        raise RuntimeError(
            "SSH_PUBLIC_KEY must contain the public key, not the PEM private key."
        )

    availability_domain = get_availability_domain(
        identity,
        tenancy,
    )

    subnet_id = env("OCI_SUBNET_OCID")

    if not subnet_id:
        subnet_id = get_public_subnet(
            network,
            compartment,
        )

    image_id = env("OCI_IMAGE_OCID")

    if not image_id:
        image_id = get_ubuntu_image(
            compute,
            compartment,
        )

    existing = find_existing_instance(
        compute,
        compartment,
    )

    if existing:

        if existing.lifecycle_state == "RUNNING":
            print("Correct instance is already RUNNING.")
            github_output("done", "true")
            return

        if existing.lifecycle_state == "STOPPED":
            raise RuntimeError(
                "Correct instance exists but is STOPPED. "
                "Start it manually in Oracle Cloud."
            )

        deadline = time.time() + RUN_MINUTES * 60

        if wait_until_running(
            compute,
            existing.id,
            deadline,
        ):
            github_output("done", "true")
            return

        print("Instance is still provisioning. Try again later.")
        return

    deadline = time.time() + RUN_MINUTES * 60

    while time.time() < deadline:

        print("\nAttempting to launch A1 Flex...")
        print("Configuration: 2 OCPU / 12 GB RAM")

        try:

            instance = launch_instance(
                compute,
                compartment,
                availability_domain,
                subnet_id,
                image_id,
                ssh_public_key,
            )

            print(f"Launch accepted: {instance.id}")

            if wait_until_running(
                compute,
                instance.id,
                deadline,
            ):
                github_output("done", "true")
                return

            print("Instance is still provisioning.")
            return

        except ServiceError as error:

            if error.status == 429:

                print(
                    f"Rate limited (429). "
                    f"Waiting {RATE_LIMIT_WAIT} seconds."
                )

                time.sleep(RATE_LIMIT_WAIT)
                continue

            if is_capacity_error(error):

                print(
                    f"A1 capacity unavailable. "
                    f"Waiting {RETRY_INTERVAL} seconds."
                )

                time.sleep(RETRY_INTERVAL)
                continue

            raise

    print("\nTime limit reached. No successful launch yet.")
    github_output("done", "false")


if __name__ == "__main__":

    try:
        main()

    except Exception as error:
        print(f"\nFAILED: {error}")
        traceback.print_exc()
        github_output("done", "false")
        sys.exit(1)
