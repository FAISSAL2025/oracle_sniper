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
OCPUS = 1
MEMORY_GB = 6

INSTANCE_NAMES = ("free-arm-server-1", "free-arm-server-2")
LEGACY_INSTANCE_NAME = "free-arm-server"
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

    key_content = env("OCI_PRIVATE_KEY", required=True).replace("\\n", "\n")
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
    for suffix in ("AD-2", "AD-3", "AD-1"):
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


def check_existing_instances(compute, compartment_id):
    instances = list_instances(compute, compartment_id)
    found = {}

    legacy = [
        item for item in instances
        if item.display_name == LEGACY_INSTANCE_NAME
        and item.lifecycle_state != "TERMINATED"
    ]
    if legacy:
        item = legacy[0]
        raise RuntimeError(
            "A legacy instance named 'free-arm-server' still exists "
            f"(state: {item.lifecycle_state}). It will not be deleted or modified. "
            "Review it in OCI before continuing with the two-instance plan."
        )

    for name in INSTANCE_NAMES:
        matches = [
            item for item in instances
            if item.display_name == name
            and item.lifecycle_state != "TERMINATED"
        ]

        if not matches:
            continue

        if len(matches) > 1:
            raise RuntimeError(f"More than one non-terminated instance named {name} exists.")

        instance = matches[0]
        config = instance.shape_config

        if (
            instance.shape != SHAPE
            or config is None
            or config.ocpus != OCPUS
            or config.memory_in_gbs != MEMORY_GB
        ):
            raise RuntimeError(
                f"Instance {name} exists with different specifications. "
                "No new instance will be created."
            )

        found[name] = instance
        print(f"{name}: {instance.lifecycle_state} ({instance.id})")

    return found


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

def wait_until_running(compute, instance_id):
    print("\nWaiting for instance to become RUNNING...")
    started = time.monotonic()

    while time.monotonic() - started < INSTANCE_WAIT_SECONDS:
        instance = compute.get_instance(instance_id).data
        state = instance.lifecycle_state
        print(f"Instance state: {state}")

        if state == "RUNNING":
            print("\nInstance is RUNNING.")
            return True

        if state in ("TERMINATED", "TERMINATING"):
            raise RuntimeError(f"Instance entered unexpected state: {state}")

        time.sleep(15)

    print("Instance is not RUNNING yet.")
    return False


# ============================================================
# CAPACITY ERROR DETECTION
# ============================================================

def is_capacity_error(error):
    if not isinstance(error, oci.exceptions.ServiceError):
        return False

    message = str(error).lower()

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
    print("OCI ALWAYS FREE A1 - TWO 1 OCPU / 6 GB INSTANCES")
    print("=" * 60)
    print(f"Region: {REGION}")
    print(f"Shape: {SHAPE}")
    print(f"Each instance: {OCPUS} OCPU / {MEMORY_GB} GB RAM")
    print(f"Boot volume per instance: {BOOT_VOLUME_GB} GB")
    print(f"Run mode: {'MANUAL' if IS_MANUAL_RUN else 'SCHEDULED'}")
    print(f"Retry window: {RUN_MINUTES} minutes")

    compartment_id = env("OCI_COMPARTMENT_OCID", required=True)
    ssh_public_key = env("SSH_PUBLIC_KEY", required=True)

    identity, compute, network = create_clients()
    print("\nOCI authentication successful.")

    domains = get_availability_domains(identity, compartment_id)
    existing = check_existing_instances(compute, compartment_id)

    # Wait for any previously accepted request before sending another.
    for name, instance in existing.items():
        if instance.lifecycle_state in ("PROVISIONING", "STARTING"):
            if not wait_until_running(compute, instance.id):
                github_output("done", "false")
                return
        elif instance.lifecycle_state != "RUNNING":
            raise RuntimeError(
                f"{name} exists in state {instance.lifecycle_state}; "
                "manual review is required before another launch."
            )

    existing = check_existing_instances(compute, compartment_id)
    if all(name in existing and existing[name].lifecycle_state == "RUNNING"
           for name in INSTANCE_NAMES):
        print("\nBoth Always Free A1 instances are RUNNING.")
        github_output("done", "true")
        return

    subnet_id = get_public_subnet(network, compartment_id)
    image_id = get_ubuntu_image(compute, compartment_id)

    print("\nAll launch requirements are ready.")
    started = time.monotonic()
    rate_limit_streak = 0

    while time.monotonic() - started < RUN_MINUTES * 60:
        existing = check_existing_instances(compute, compartment_id)

        missing = [name for name in INSTANCE_NAMES if name not in existing]
        if not missing:
            if all(existing[name].lifecycle_state == "RUNNING" for name in INSTANCE_NAMES):
                print("\nBoth Always Free A1 instances are RUNNING.")
                github_output("done", "true")
                return

            github_output("done", "false")
            return

        # The second instance starts its AD rotation one position later,
        # so the two requests do not always begin in the same AD.
        display_name = missing[0]
        slot_index = INSTANCE_NAMES.index(display_name)
        rotation = domains[slot_index % len(domains):] + domains[:slot_index % len(domains)]

        launched = False

        for domain in rotation:
            print(f"\nTrying {display_name} in {domain}...")

            try:
                instance = launch_instance(
                    compute,
                    compartment_id,
                    domain,
                    subnet_id,
                    image_id,
                    ssh_public_key,
                    display_name,
                )
                launched = True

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
                    print("\nOracle host capacity is unavailable.")

                print(f"Oracle response: {error.message}")
                print(f"Waiting {wait_time:.1f} seconds before the next AD attempt...")
                time.sleep(wait_time)
                continue

            # A successful launch request must be tracked; never launch
            # another instance until this one reaches RUNNING.
            if not wait_until_running(compute, instance.id):
                github_output("done", "false")
                return

            rate_limit_streak = 0
            break

        if launched:
            # Re-check both slots, then proceed to the next missing instance.
            continue

        remaining = RUN_MINUTES * 60 - (time.monotonic() - started)
        if remaining > 0:
            wait_time = min(RETRY_INTERVAL, remaining)
            print(f"All ADs tried for {display_name}; retrying the rotation in {wait_time:.0f}s.")
            time.sleep(wait_time)

    existing = check_existing_instances(compute, compartment_id)
    complete = all(
        name in existing and existing[name].lifecycle_state == "RUNNING"
        for name in INSTANCE_NAMES
    )

    github_output("done", "true" if complete else "false")
    print("\nBoth instances obtained." if complete else "\nRetry period finished; one or both instances are still missing.")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        stop(str(error))
