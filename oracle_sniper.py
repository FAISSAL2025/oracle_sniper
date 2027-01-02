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

INSTANCE_NAME = "free-arm-server-2ocpu-12gb"
BOOT_VOLUME_GB = 50

OS_NAME = "Canonical Ubuntu"
OS_VERSION = "24.04"

IS_MANUAL_RUN = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
RUN_MINUTES = 345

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

    key_content = env("OCI_PRIVATE_KEY", required=True).replace("\n", "\n")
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

    identity = oci.identity.IdentityClient(config, signer=signer, retry_strategy=NO_RETRY)
    compute = oci.core.ComputeClient(config, signer=signer, retry_strategy=NO_RETRY)
    network = oci.core.VirtualNetworkClient(config, signer=signer, retry_strategy=NO_RETRY)

    return identity, compute, network


# ============================================================
# AVAILABILITY DOMAINS
# ============================================================

def get_availability_domains(identity, compartment_id):
    response = identity.list_availability_domains(compartment_id=compartment_id)
    by_name = {suffix: item.name for item in response.data for suffix in ("AD-1", "AD-2", "AD-3") if item.name.endswith("-" + suffix)}

    ordered = []
    for suffix in ("AD-1", "AD-2", "AD-3"):
        if suffix in by_name:
            ordered.append(by_name[suffix])

    if not ordered:
        raise RuntimeError("No Frankfurt Availability Domains were returned.")

    print("Availability Domain rotation:")
    for domain in ordered:
        print(f" - {domain}")

    return ordered


# ============================================================
# PUBLIC SUBNET WITH INTERNET ROUTE
# ============================================================

def has_internet_route(network, subnet):
    route_table = network.get_route_table(subnet.route_table_id).data

    for rule in route_table.route_rules:
        if (
            rule.destination == "0.0.0.0/0"
            and rule.destination_type == "CIDR_BLOCK"
            and rule.network_entity_id
        ):
            try:
                gateway = network.get_internet_gateway(rule.network_entity_id).data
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
        subnet for subnet in response.data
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
        image for image in response.data
        if image.lifecycle_state == "AVAILABLE"
    ]

    if not images:
        raise RuntimeError("No compatible Ubuntu 24.04 image found for A1 Flex.")

    image = images[0]
    print(f"Ubuntu image found: {image.id}")
    print(f"Image name: {image.display_name}")
    return image.id


# ============================================================
# EXISTING INSTANCE CHECK
# ============================================================

def list_instances(compute, compartment_id):
    response = oci.pagination.list_call_get_all_results(
        compute.list_instances,
        compartment_id=compartment_id,
    )
    return response.data


def check_existing_instance(compute, compartment_id):
    instances = list_instances(compute, compartment_id)
    matches = [
        item for item in instances
        if item.display_name == INSTANCE_NAME
        and item.lifecycle_state != "TERMINATED"
    ]

    if not matches:
        return None
    if len(matches) > 1:
        raise RuntimeError(f"More than one non-terminated instance named {INSTANCE_NAME} exists.")

    instance = matches[0]
    config = instance.shape_config
    if (
        instance.shape != SHAPE
        or config is None
        or config.ocpus != OCPUS
        or config.memory_in_gbs != MEMORY_GB
    ):
        raise RuntimeError(
            f"Instance {INSTANCE_NAME} exists with different specifications. "
            "No existing instance will be modified or deleted."
        )

    print(f"{INSTANCE_NAME}: {instance.lifecycle_state} ({instance.id})")
    return instance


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
    display_name,
):
    source_details = oci.core.models.InstanceSourceViaImageDetails(
        image_id=image_id,
        boot_volume_size_in_gbs=BOOT_VOLUME_GB,
    )

    vnic_details = oci.core.models.CreateVnicDetails(
        subnet_id=subnet_id,
        assign_public_ip=True,
    )

    shape_config = oci.core.models.LaunchInstanceShapeConfigDetails(
        ocpus=OCPUS,
        memory_in_gbs=MEMORY_GB,
    )

    details = oci.core.models.LaunchInstanceDetails(
        compartment_id=compartment_id,
        availability_domain=availability_domain,
        display_name=display_name,
        shape=SHAPE,
        shape_config=shape_config,
        source_details=source_details,
        create_vnic_details=vnic_details,
        metadata={"ssh_authorized_keys": ssh_public_key},
    )

    instance = compute.launch_instance(details).data

    print("\nInstance launch request accepted.")
    print(f"Name: {display_name}")
    print(f"Availability Domain: {availability_domain}")
    print(f"Instance ID: {instance.id}")
    print(f"Instance state: {instance.lifecycle_state}")

    return instance


# ============================================================
# WAIT FOR INSTANCE
# ============================================================

def wait_until_running(compute, instance_id, timeout_seconds=INSTANCE_WAIT_SECONDS):
    print("\nWaiting for instance to become RUNNING...")
    started = time.monotonic()

    while time.monotonic() - started < timeout_seconds:
        instance = compute.get_instance(instance_id).data
        state = instance.lifecycle_state
        print(f"Instance state: {state}")

        if state == "RUNNING":
            print("\nInstance is RUNNING.")
            return True

        if state in ("TERMINATED", "TERMINATING"):
            raise RuntimeError(f"Instance entered unexpected state: {state}")

        time.sleep(15)

    print("Instance did not reach RUNNING within the timeout.")
    return False


def start_instance_and_wait(compute, instance_id):
    instance = compute.get_instance(instance_id).data
    if instance.lifecycle_state == "RUNNING":
        print("Instance is already RUNNING.")
        return True

    if instance.lifecycle_state == "STOPPING":
        print("\nWaiting for the previous STOP operation to finish...")
        started = time.monotonic()
        timeout_seconds = INSTANCE_WAIT_SECONDS
        while time.monotonic() - started < timeout_seconds:
            instance = compute.get_instance(instance_id).data
            if instance.lifecycle_state == "STOPPED":
                break
            if instance.lifecycle_state == "RUNNING":
                return True
            if instance.lifecycle_state in ("TERMINATED", "TERMINATING"):
                raise RuntimeError(f"Instance entered unexpected state: {instance.lifecycle_state}")
            time.sleep(15)
        else:
            return False

    if instance.lifecycle_state == "STOPPED":
        print("\nSending START action...")
        compute.instance_action(instance_id, "START")
    elif instance.lifecycle_state in ("STARTING", "PROVISIONING"):
        print(f"Instance is in {instance.lifecycle_state}; waiting for RUNNING.")
    else:
        raise RuntimeError(
            f"Cannot safely start instance from state {instance.lifecycle_state}."
        )

    return wait_until_running(compute, instance_id)


# ============================================================
# CAPACITY ERROR DETECTION
# ============================================================

def is_capacity_error(error):
    if not isinstance(error, oci.exceptions.ServiceError):
        return False

    message = str(error).lower()

    if error.status == 429 or getattr(error, "code", None) in ("LimitExceeded", "ServiceLimitExceeded"):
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
    print("OCI A1 - SEARCH ONLY FOR 2 OCPU / 12 GB")
    print("=" * 60)
    print(f"Region: {REGION}")
    print(f"Shape: {SHAPE}")
    print(f"Target instance: {OCPUS} OCPU / {MEMORY_GB} GB RAM")
    print("Availability Domain order: AD-1, AD-2, AD-3")
    print(f"Boot volume: {BOOT_VOLUME_GB} GB")
    print(f"Run mode: {'MANUAL' if IS_MANUAL_RUN else 'SCHEDULED'}")
    print(f"Retry window: {RUN_MINUTES} minutes")

    compartment_id = env("OCI_COMPARTMENT_OCID", required=True)
    ssh_public_key = env("SSH_PUBLIC_KEY", required=True)

    identity, compute, network = create_clients()
    print("\nOCI authentication successful.")

    domains = get_availability_domains(identity, compartment_id)
    existing = check_existing_instance(compute, compartment_id)

    if existing:
        print(f"\nTarget instance already exists: {existing.id}")
        complete = start_instance_and_wait(compute, existing.id)
        github_output("done", "true" if complete else "false")
        return

    subnet_id = get_public_subnet(network, compartment_id)
    image_id = get_ubuntu_image(compute, compartment_id)

    print("\nAll launch requirements are ready.")
    started = time.monotonic()
    rate_limit_streak = 0

    while time.monotonic() - started < RUN_MINUTES * 60:
        for domain in domains:
            if time.monotonic() - started >= RUN_MINUTES * 60:
                break

            print(f"\nTrying the 2/12 instance in {domain}...")
            try:
                instance = launch_instance(
                    compute,
                    compartment_id,
                    domain,
                    subnet_id,
                    image_id,
                    ssh_public_key,
                    INSTANCE_NAME,
                )
            except oci.exceptions.ServiceError as error:
                if not is_capacity_error(error):
                    raise

                if error.status == 429:
                    rate_limit_streak += 1
                    ceiling = min(
                        RATE_LIMIT_BASE_WAIT * (2 ** (rate_limit_streak - 1)),
                        RATE_LIMIT_MAX_WAIT,
                    )
                    wait_time = random.uniform(ceiling * 0.8, ceiling)
                    print("\nOracle API rate limit reached (HTTP 429).")
                else:
                    wait_time = RETRY_INTERVAL
                    print("\nOracle capacity or service limit rejected this attempt.")

                print(f"Oracle response: {error.message}")
                print(f"Waiting {wait_time:.1f} seconds before the next AD attempt...")
                time.sleep(wait_time)
                continue

            # The launch was accepted: keep the VM running; do not stop it.
            # Verify RUNNING before reporting success.
            rate_limit_streak = 0
            complete = wait_until_running(compute, instance.id)
            github_output("done", "true" if complete else "false")
            return

        remaining = RUN_MINUTES * 60 - (time.monotonic() - started)
        if remaining > 0:
            wait_time = min(RETRY_INTERVAL, remaining)
            print(f"All three ADs tried; restarting AD-1/AD-2/AD-3 rotation in {wait_time:.0f}s.")
            time.sleep(wait_time)

    github_output("done", "false")
    print("\nRetry period finished; no 2 OCPU / 12 GB instance was obtained.")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        stop(str(error))
