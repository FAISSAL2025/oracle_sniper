import os
import random
import sys
import time
import oci


# ============================================================
# CONFIGURATION
# ============================================================

REGION = "eu-frankfurt-1"

SHAPE = "VM.Standard.A1.Flex"
OCPUS = 2
MEMORY_GB = 12

DISPLAY_NAME = "free-arm-server"
BOOT_VOLUME_GB = 100

OS_NAME = "Canonical Ubuntu"
OS_VERSION = "24.04"

# Manual runs get the longest practical GitHub-hosted job window.
# Scheduled runs retain the original 12-minute window.
IS_MANUAL_RUN = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
RUN_MINUTES = 345  # Same retry window for scheduled and manual runs.

RETRY_INTERVAL = 80
RATE_LIMIT_BASE_WAIT = 10
RATE_LIMIT_MAX_WAIT = 60
INSTANCE_WAIT_SECONDS = 20 * 60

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
    user = env("OCI_USER_OCID", required=True)
    fingerprint = env("OCI_FINGERPRINT", required=True)

    key_content = env("OCI_PRIVATE_KEY", required=True)
    key_content = key_content.replace("\\n", "\n")

    passphrase = env("OCI_KEY_PASSPHRASE")

    config = {
        "user": user,
        "tenancy": tenancy,
        "fingerprint": fingerprint,
        "region": env("OCI_REGION", REGION),
        "key_content": key_content,
    }

    signer = oci.signer.Signer(
        tenancy=tenancy,
        user=user,
        fingerprint=fingerprint,
        private_key_file_location=None,
        private_key_content=key_content,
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

    return identity, compute, network


# ============================================================
# AVAILABILITY DOMAIN
# ============================================================

def get_availability_domain(identity, compartment_id):

    response = identity.list_availability_domains(
        compartment_id=compartment_id
    )

    if not response.data:
        raise RuntimeError("No availability domain found.")

    domain = response.data[0].name

    print(f"Availability Domain: {domain}")

    return domain


# ============================================================
# PUBLIC SUBNET WITH INTERNET ROUTE
# ============================================================

def has_internet_route(network, subnet):

    route_table = network.get_route_table(
        subnet.route_table_id
    ).data

    for rule in route_table.route_rules:

        if (
            rule.destination == "0.0.0.0/0"
            and rule.destination_type == "CIDR_BLOCK"
            and rule.network_entity_id
        ):
            try:
                gateway = network.get_internet_gateway(
                    rule.network_entity_id
                ).data

                if gateway.is_enabled:
                    return True

            except oci.exceptions.ServiceError:
                continue

    return False


def get_public_subnet(network, compartment_id):

    response = oci.pagination.list_call_get_all_results(
        network.list_subnets,
        compartment_id=compartment_id,
    )

    candidates = [
        subnet
        for subnet in response.data
        if subnet.lifecycle_state == "AVAILABLE"
        and not subnet.prohibit_public_ip_on_vnic
    ]

    for subnet in candidates:

        if has_internet_route(network, subnet):

            print(f"Public subnet found: {subnet.id}")
            print(f"Subnet name: {subnet.display_name}")

            return subnet.id

    raise RuntimeError(
        "No available public subnet with an enabled Internet Gateway route was found."
    )


# ============================================================
# UBUNTU IMAGE
# ============================================================

def get_ubuntu_image(compute, compartment_id):

    response = oci.pagination.list_call_get_all_results(
        compute.list_images,
        compartment_id=compartment_id,
        operating_system=OS_NAME,
        operating_system_version=OS_VERSION,
        shape=SHAPE,
        sort_by="TIMECREATED",
        sort_order="DESC",
    )

    images = [
        image
        for image in response.data
        if image.lifecycle_state == "AVAILABLE"
    ]

    if not images:
        raise RuntimeError(
            "No compatible Ubuntu 24.04 image found for A1 Flex."
        )

    image = images[0]

    print(f"Ubuntu image found: {image.id}")
    print(f"Image name: {image.display_name}")

    return image.id


# ============================================================
# EXISTING INSTANCE CHECK
# ============================================================

def find_existing_instance(compute, compartment_id):

    response = oci.pagination.list_call_get_all_results(
        compute.list_instances,
        compartment_id=compartment_id,
    )

    for instance in response.data:

        if instance.display_name != DISPLAY_NAME:
            continue

        if instance.lifecycle_state == "TERMINATED":
            continue

        shape_config = instance.shape_config

        correct_shape = (
            instance.shape == SHAPE
            and shape_config is not None
            and shape_config.ocpus == OCPUS
            and shape_config.memory_in_gbs == MEMORY_GB
        )

        if not correct_shape:
            raise RuntimeError(
                "An instance with the target name already exists "
                "but has different specifications. "
                "No new instance will be created."
            )

        print("Matching instance already exists.")
        print(f"Instance ID: {instance.id}")
        print(f"Instance state: {instance.lifecycle_state}")

        return instance

    return None


# ============================================================
# INSTANCE LAUNCH
# ============================================================

def launch_instance(
    compute,
    compartment_id,
    availability_domain,
    subnet_id,
    image_id,
    ssh_public_key,
):

    source_details = (
        oci.core.models.InstanceSourceViaImageDetails(
            image_id=image_id,
            boot_volume_size_in_gbs=BOOT_VOLUME_GB,
        )
    )

    vnic_details = (
        oci.core.models.CreateVnicDetails(
            subnet_id=subnet_id,
            assign_public_ip=True,
        )
    )

    shape_config = (
        oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=OCPUS,
            memory_in_gbs=MEMORY_GB,
        )
    )

    details = oci.core.models.LaunchInstanceDetails(
        compartment_id=compartment_id,
        availability_domain=availability_domain,
        display_name=DISPLAY_NAME,
        shape=SHAPE,
        shape_config=shape_config,
        source_details=source_details,
        create_vnic_details=vnic_details,
        metadata={
            "ssh_authorized_keys": ssh_public_key,
        },
    )

    response = compute.launch_instance(details)

    instance = response.data

    print("\nInstance launch request accepted.")
    print(f"Instance ID: {instance.id}")
    print(f"Instance state: {instance.lifecycle_state}")

    return instance


# ============================================================
# WAIT FOR INSTANCE
# ============================================================

def wait_until_running(compute, instance_id):

    print("\nWaiting for instance to become RUNNING...")

    started = time.monotonic()

    while time.monotonic() - started < INSTANCE_WAIT_SECONDS:

        instance = compute.get_instance(instance_id).data
        state = instance.lifecycle_state

        print(f"Instance state: {state}")

        if state == "RUNNING":
            print("\nInstance is RUNNING.")
            github_output("done", "true")
            return True

        if state in ("TERMINATED", "TERMINATING"):
            raise RuntimeError(
                f"Instance entered unexpected state: {state}"
            )

        time.sleep(15)

    print("Instance is not RUNNING yet.")
    github_output("done", "false")

    return False


# ============================================================
# CAPACITY ERROR DETECTION
# ============================================================

def is_capacity_error(error):

    message = str(error).lower()

    if not isinstance(error, oci.exceptions.ServiceError):
        return False

    if error.status == 429:
        return True

    capacity_terms = (
        "out of host capacity",
        "capacity",
        "limit exceeded",
        "service limit",
    )

    if error.status in (409, 500, 503):
        return any(term in message for term in capacity_terms)

    return False


# ============================================================
# MAIN
# ============================================================

def main():

    print("=" * 60)
    print("OCI ALWAYS FREE A1 SNIPER")
    print("=" * 60)

    print(f"Region: {REGION}")
    print(f"Shape: {SHAPE}")
    print(f"OCPUs: {OCPUS}")
    print(f"Memory: {MEMORY_GB} GB")
    print(f"Boot volume: {BOOT_VOLUME_GB} GB")
    print(f"Run mode: {'MANUAL' if IS_MANUAL_RUN else 'SCHEDULED'}")
    print(f"Retry window: {RUN_MINUTES} minutes")

    compartment_id = env(
        "OCI_COMPARTMENT_OCID",
        required=True,
    )

    ssh_public_key = env(
        "SSH_PUBLIC_KEY",
        required=True,
    )

    identity, compute, network = create_clients()

    print("\nOCI authentication successful.")

    # Check for an existing instance before attempting a launch.
    existing = find_existing_instance(
        compute,
        compartment_id,
    )

    if existing:

        if existing.lifecycle_state == "RUNNING":
            github_output("done", "true")
            print("Target instance is already running.")
            return

        if existing.lifecycle_state in (
            "PROVISIONING",
            "STARTING",
        ):
            wait_until_running(compute, existing.id)
            return

        raise RuntimeError(
            "A matching instance already exists but is not running. "
            f"Current state: {existing.lifecycle_state}"
        )

    availability_domain = get_availability_domain(
        identity,
        compartment_id,
    )

    subnet_id = get_public_subnet(
        network,
        compartment_id,
    )

    image_id = get_ubuntu_image(
        compute,
        compartment_id,
    )

    print("\nAll launch requirements are ready.")

    started = time.monotonic()
    rate_limit_streak = 0

    while time.monotonic() - started < RUN_MINUTES * 60:

        print("\nAttempting to launch A1 Flex instance...")

        # Retry only the launch request.
        # Never retry launching after a request has been accepted.

        try:

            instance = launch_instance(
                compute,
                compartment_id,
                availability_domain,
                subnet_id,
                image_id,
                ssh_public_key,
            )

        except oci.exceptions.ServiceError as error:

            if not is_capacity_error(error):
                raise

            if error.status == 429:
                rate_limit_streak += 1
                backoff_ceiling = min(
                    RATE_LIMIT_BASE_WAIT * (2 ** (rate_limit_streak - 1)),
                    RATE_LIMIT_MAX_WAIT,
                )
                wait_time = random.uniform(
                    backoff_ceiling * 0.8,
                    backoff_ceiling,
                )
                print("\nOracle API rate limit reached (HTTP 429).")
            else:
                # Keep the 429 streak: capacity errors do not reset rate-limit backoff.
                wait_time = RETRY_INTERVAL
                print("\nOracle host capacity is unavailable.")

            print(f"Oracle response: {error.message}")
            print(f"Retrying in {wait_time:.1f} seconds...")

            remaining = (
                RUN_MINUTES * 60
                - (time.monotonic() - started)
            )

            if remaining <= 0:
                break

            time.sleep(min(wait_time, remaining))
            continue

        # Launch was accepted. From this point onward,
        # do not send another launch request.
        wait_until_running(compute, instance.id)
        return

    github_output("done", "false")

    print("\nRetry period finished.")
    print("No instance was created. A later run can retry.")


# ============================================================
# ENTRY POINT
# ============================================================

if __name__ == "__main__":

    try:
        main()

    except Exception as error:
        stop(str(error))
