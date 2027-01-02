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

RUN_SOURCE = os.environ.get("RUN_SOURCE", "manual").strip().lower()
RUN_MINUTES = 325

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

    requested_region = env("OCI_REGION")
    if requested_region and requested_region != REGION:
        raise RuntimeError(
            f"Region mismatch: this project is locked to {REGION}, "
            f"but OCI_REGION is set to {requested_region}. No OCI action was taken."
        )

    config = {
        "user": user,
        "tenancy": tenancy,
        "fingerprint": fingerprint,
        "region": REGION,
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
        and subnet.availability_domain is None
    ]

    for subnet in candidates:
        if has_internet_route(network, subnet):
            print(f"Public subnet found: {subnet.id}")
            print(f"Subnet name: {subnet.display_name}")
            return subnet.id

    raise RuntimeError(
        "No AVAILABLE public regional subnet (availability_domain=null) with "
        "an enabled Internet Gateway route was found. AD-specific subnets are "
        "not used because the search rotates across AD-1, AD-2 and AD-3."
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


def check_other_a1_instances(identity, compute, tenancy_id, target_instance):
    """Fail closed if another non-terminated A1 Flex VM exists anywhere visible in the tenancy."""
    compartments = oci.pagination.list_call_get_all_results(
        identity.list_compartments,
        compartment_id=tenancy_id,
        compartment_id_in_subtree=True,
        access_level="ANY",
    ).data

    compartment_ids = [tenancy_id]
    compartment_ids.extend(
        item.id for item in compartments
        if item.lifecycle_state == "ACTIVE"
    )

    target_id = target_instance.id if target_instance else None
    other_instances = []
    for compartment_id in dict.fromkeys(compartment_ids):
        for instance in list_instances(compute, compartment_id):
            if (
                instance.shape == SHAPE
                and instance.lifecycle_state != "TERMINATED"
                and instance.id != target_id
            ):
                other_instances.append(instance)

    if other_instances:
        details = "; ".join(
            f"{item.display_name} ({item.lifecycle_state}, {item.shape_config.ocpus if item.shape_config else '?'} OCPU)"
            for item in other_instances
        )
        raise RuntimeError(
            "Another non-terminated VM.Standard.A1.Flex instance exists in the tenancy: "
            f"{details}. The 2 OCPU / 12 GB target will not be launched or changed. "
            "No existing instance was stopped or deleted."
        )

    print(f"A1 quota pre-check passed across {len(compartment_ids)} tenancy compartments.")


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
        instance = call_with_transient_retry(
            lambda: compute.get_instance(instance_id).data,
            "instance state check",
        )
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
    instance = call_with_transient_retry(
        lambda: compute.get_instance(instance_id).data,
        "existing instance lookup",
    )
    if instance.lifecycle_state == "RUNNING":
        print("Instance is already RUNNING.")
        return True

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

    if error.status == 429:
        return True

    if getattr(error, "code", None) in ("LimitExceeded", "ServiceLimitExceeded"):
        return True

    message = str(error).lower()
    capacity_terms = (
        "out of host capacity",
        "capacity",
        "limit exceeded",
        "service limit",
    )

    if error.status == 409:
        return any(term in message for term in capacity_terms)

    # Retry transient OCI service-side failures instead of ending the whole session.
    return error.status in (500, 502, 503, 504)


def call_with_transient_retry(operation, description, max_attempts=5):
    """Retry safe OCI read operations on throttling and transient server errors."""
    for attempt in range(1, max_attempts + 1):
        try:
            return operation()
        except oci.exceptions.ServiceError as error:
            transient = error.status == 429 or error.status in (500, 502, 503, 504)
            if not transient or attempt == max_attempts:
                raise

            wait_time = min(10 * (2 ** (attempt - 1)), 60)
            print(
                f"Temporary OCI error during {description} "
                f"(HTTP {error.status}); retry {attempt}/{max_attempts - 1} "
                f"in {wait_time}s."
            )
            time.sleep(wait_time)


# ============================================================
# MAIN
# ============================================================

def main():
    script_started = time.monotonic()

    if RUN_SOURCE not in ("manual", "automated"):
        raise RuntimeError("RUN_SOURCE must be either 'manual' or 'automated'.")

    print("=" * 60)
    print("OCI A1 - SEARCH ONLY FOR 2 OCPU / 12 GB")
    print("=" * 60)
    print(f"Region: {REGION}")
    print(f"Shape: {SHAPE}")
    print(f"Target instance: {OCPUS} OCPU / {MEMORY_GB} GB RAM")
    print("Availability Domain order: AD-1, AD-2, AD-3")
    print(f"Boot volume: {BOOT_VOLUME_GB} GB")
    print(f"Run source: {'AUTOMATED (Cloudflare scheduler)' if RUN_SOURCE == 'automated' else 'MANUAL (user dispatch)'}")
    print(f"Search deadline: {RUN_MINUTES} minutes from script start; startup allowance: up to {INSTANCE_WAIT_SECONDS // 60} minutes")

    compartment_id = env("OCI_COMPARTMENT_OCID", required=True)
    ssh_public_key = env("SSH_PUBLIC_KEY", required=True)

    identity, compute, network = create_clients()
    print("\nOCI authentication successful.")

    print(f"Connected OCI region: {REGION}")
    domains = call_with_transient_retry(
        lambda: get_availability_domains(identity, compartment_id),
        "availability-domain lookup",
    )
    existing = call_with_transient_retry(
        lambda: check_existing_instance(compute, compartment_id),
        "existing target-instance lookup",
    )
    # This check is deliberately fail-closed: permission errors are not retried or bypassed.
    call_with_transient_retry(
        lambda: check_other_a1_instances(
            identity,
            compute,
            env("OCI_TENANCY_OCID", required=True),
            existing,
        ),
        "A1 quota pre-check",
    )

    if existing:
        print(f"\nTarget instance already exists: {existing.id}")
        complete = start_instance_and_wait(compute, existing.id)
        github_output("done", "true" if complete else "false")
        return

    subnet_id = call_with_transient_retry(
        lambda: get_public_subnet(network, compartment_id),
        "regional public-subnet lookup",
    )
    image_id = call_with_transient_retry(
        lambda: get_ubuntu_image(compute, compartment_id),
        "Ubuntu image lookup",
    )

    print("\nAll launch requirements are ready.")
    search_deadline = script_started + RUN_MINUTES * 60
    rate_limit_streak = 0

    while time.monotonic() < search_deadline:
        for domain in domains:
            if time.monotonic() >= search_deadline:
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
                remaining = search_deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(min(wait_time, remaining))
                continue

            # The launch was accepted: keep the VM running; do not stop it.
            # Verify RUNNING before reporting success.
            rate_limit_streak = 0
            complete = wait_until_running(compute, instance.id)
            github_output("done", "true" if complete else "false")
            return

        remaining = search_deadline - time.monotonic()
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
