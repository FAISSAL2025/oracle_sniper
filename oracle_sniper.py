
"""
OCI Always Free A1 "sniper".

Keeps trying to launch one VM.Standard.A1.Flex instance
with exactly 2 OCPU and 12 GB RAM until Oracle has capacity.

Designed for GitHub Actions.
Safe for public repositories: sensitive information is redacted.
"""

import os
import re
import sys
import time

import oci

IN_GITHUB = os.environ.get("GITHUB_ACTIONS") == "true"

# --------------------------------------------------------------------------- #
# Redaction
# --------------------------------------------------------------------------- #

_REDACT_PATTERNS = [
    (re.compile(r"ocid1\.[A-Za-z0-9._-]+"), "ocid1.***"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"), "x.x.x.x"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "***@***"),
    (re.compile(r"\b[A-Za-z0-9]{4}:[A-Z]{2}-[A-Z]+-\d-(AD-\d)\b"), r"****:\1"),
    (re.compile(r"(?:[0-9a-f]{2}:){15}[0-9a-f]{2}", re.I), "**:**"),
    (re.compile(r"-----BEGIN[\s\S]*?-----END[^-]*-----"), "[private key]"),
    (re.compile(r"https?://\S+"), "[url]"),
]


def redact(text):
    text = str(text)
    for pattern, repl in _REDACT_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def mask(value):
    if IN_GITHUB and value:
        print(f"::add-mask::{value}", flush=True)


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {redact(msg)}", flush=True)


def fail(msg):
    log(f"ERROR: {msg}")
    sys.exit(1)


def describe_error(err):
    return redact(f"HTTP {err.status} {err.code}: {err.message}")


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #


def env(name, default=None, required=False):
    value = os.environ.get(name, "").strip()
    if not value:
        if required:
            fail(f"Missing required setting: {name}")
        return default
    return value


TENANCY = env("OCI_TENANCY_OCID", required=True)

OCI_CONFIG = {
    "user": env("OCI_USER_OCID", required=True),
    "tenancy": TENANCY,
    "fingerprint": env("OCI_FINGERPRINT", required=True),
    "key_content": env("OCI_PRIVATE_KEY", required=True),
    "region": env("OCI_REGION", "eu-frankfurt-1"),
}

if env("OCI_KEY_PASSPHRASE"):
    OCI_CONFIG["pass_phrase"] = env("OCI_KEY_PASSPHRASE")

COMPARTMENT = env("OCI_COMPARTMENT_OCID", TENANCY)
SSH_PUBLIC_KEY = env("SSH_PUBLIC_KEY", required=True)

if "PRIVATE KEY" in SSH_PUBLIC_KEY or not SSH_PUBLIC_KEY.startswith(
    ("ssh-", "ecdsa-")
):
    fail(
        "SSH_PUBLIC_KEY must contain the public key from your .pub file."
    )

SUBNET_OCID = env("OCI_SUBNET_OCID")
IMAGE_OCID = env("OCI_IMAGE_OCID")
AVAILABILITY_DOMAIN = env("OCI_AVAILABILITY_DOMAIN")

SHAPE = env("SHAPE", "VM.Standard.A1.Flex")

# Exactly one size: no smaller fallback.
OCPUS = 2
MEMORY_GB = 12

# Reject conflicting legacy configuration.
configured_shapes = env("SHAPE_CONFIGS")
if configured_shapes:
    normalized = configured_shapes.replace(" ", "")
    if normalized != "2:12":
        fail("SHAPE_CONFIGS must be exactly '2:12'.")

if not SHAPE.endswith(".Flex"):
    fail("This script is configured for a Flex shape only.")

BOOT_VOLUME_GB = int(env("BOOT_VOLUME_GB", "100"))
DISPLAY_NAME = env("DISPLAY_NAME", "free-arm-server")
OS_NAME = env("OS_NAME", "Canonical Ubuntu")
OS_VERSION = env("OS_VERSION", "24.04")

RETRY_INTERVAL = int(env("RETRY_INTERVAL_SECONDS", "60"))
RUN_MINUTES = float(env("RUN_MINUTES", "25"))

NO_RETRY = oci.retry.NoneRetryStrategy()


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def set_github_output(key, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{key}={value}\n")


def is_capacity_error(err):
    return "capacity" in f"{err.code} {err.message}".lower()


def find_existing_instance(compute):
    instances = oci.pagination.list_call_get_all_results(
        compute.list_instances,
        compartment_id=COMPARTMENT,
        display_name=DISPLAY_NAME,
    ).data

    for inst in instances:
        if inst.lifecycle_state not in ("TERMINATED", "TERMINATING"):
            return inst

    return None


def pick_availability_domain(identity):
    if AVAILABILITY_DOMAIN:
        return AVAILABILITY_DOMAIN

    ads = identity.list_availability_domains(
        compartment_id=TENANCY
    ).data

    if not ads:
        fail("No availability domains found. Check region and credentials.")

    mask(ads[0].name)
    return ads[0].name


def has_internet_route(network, route_table_id):
    try:
        rules = network.get_route_table(route_table_id).data.route_rules or []
    except oci.exceptions.ServiceError:
        return False

    return any(
        r.network_entity_id
        and r.network_entity_id.startswith("ocid1.internetgateway")
        and r.destination == "0.0.0.0/0"
        for r in rules
    )


def pick_subnet(network):
    if SUBNET_OCID:
        return SUBNET_OCID

    subnets = oci.pagination.list_call_get_all_results(
        network.list_subnets,
        compartment_id=COMPARTMENT,
        lifecycle_state="AVAILABLE",
    ).data

    usable = [
        s for s in subnets
        if not s.prohibit_public_ip_on_vnic
        and has_internet_route(network, s.route_table_id)
    ]

    if not usable:
        fail(
            "No public subnet with an internet gateway found. "
            "Use an OCI VCN with Internet Connectivity."
        )

    log(
        f"Internet-connected public subnet found "
        f"({len(usable)} available, using the first)."
    )

    return usable[0].id


def pick_image(compute):
    if IMAGE_OCID:
        return IMAGE_OCID

    images = compute.list_images(
        compartment_id=COMPARTMENT,
        operating_system=OS_NAME,
        operating_system_version=OS_VERSION,
        shape=SHAPE,
        sort_by="TIMECREATED",
        sort_order="DESC",
    ).data

    preferred = [
        i for i in images
        if "minimal" not in i.display_name.lower()
        and "gpu" not in i.display_name.lower()
    ]

    chosen = (preferred or images or [None])[0]

    if chosen is None:
        fail(
            f"No image found for {OS_NAME} {OS_VERSION} on {SHAPE}. "
            "Set OCI_IMAGE_OCID."
        )

    log(f"Using image: {chosen.display_name}")
    return chosen.id


def wait_until_running(compute, instance_id, timeout=600):
    end = time.time() + timeout
    state = None

    while time.time() < end:
        state = compute.get_instance(instance_id).data.lifecycle_state

        if state in ("RUNNING", "TERMINATED", "TERMINATING"):
            return state

        time.sleep(10)

    return state


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #


def run():
    identity = oci.identity.IdentityClient(OCI_CONFIG)
    compute = oci.core.ComputeClient(OCI_CONFIG)
    network = oci.core.VirtualNetworkClient(OCI_CONFIG)

    existing = find_existing_instance(compute)

    if existing:
        state = existing.lifecycle_state

        if state == "RUNNING":
            log("A matching instance is already RUNNING. Nothing to do.")
            set_github_output("done", "true")
            return

        if state == "STOPPED":
            log(
                "A matching instance exists but is STOPPED. "
                "Manual action is required."
            )
            return

        log(f"Matching instance exists in state {state}. Waiting...")

        state = wait_until_running(compute, existing.id)

        if state == "RUNNING":
            log("The existing instance is now RUNNING.")
            set_github_output("done", "true")
        else:
            log(f"Existing instance is not ready. Last state: {state}")

        return

    ad = pick_availability_domain(identity)
    subnet_id = pick_subnet(network)
    image_id = pick_image(compute)

    log(
        f"Region {OCI_CONFIG['region']} | {SHAPE} | "
        f"target: {OCPUS} OCPU/{MEMORY_GB} GB RAM"
    )

    deadline = time.time() + RUN_MINUTES * 60
    attempt = 0

    while time.time() < deadline:
        attempt += 1

        details = oci.core.models.LaunchInstanceDetails(
            compartment_id=COMPARTMENT,
            availability_domain=ad,
            display_name=DISPLAY_NAME,
            shape=SHAPE,
            shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
                ocpus=OCPUS,
                memory_in_gbs=MEMORY_GB,
            ),
            source_details=oci.core.models.InstanceSourceViaImageDetails(
                image_id=image_id,
                boot_volume_size_in_gbs=BOOT_VOLUME_GB,
            ),
            create_vnic_details=oci.core.models.CreateVnicDetails(
                subnet_id=subnet_id,
                assign_public_ip=True,
            ),
            metadata={
                "ssh_authorized_keys": SSH_PUBLIC_KEY
            },
        )

        try:
            inst = compute.launch_instance(
                details,
                retry_strategy=NO_RETRY,
            ).data

        except oci.exceptions.ServiceError as err:
            if is_capacity_error(err):
                log(
                    f"#{attempt} 2 OCPU/12 GB: out of capacity. "
                    "Retrying..."
                )
                time.sleep(RETRY_INTERVAL)
                continue

            if err.status == 429:
                log(f"#{attempt} rate limited (429). Backing off.")
                time.sleep(RETRY_INTERVAL * 3)
                continue

            if (
                err.code == "LimitExceeded"
                or "service limit" in (err.message or "").lower()
            ):
                log(
                    "Oracle service limit exceeded. "
                    "Check your A1 quota and existing instances."
                )
                set_github_output("done", "true")
                return

            raise

        mask(inst.id)

        log("Launch accepted with 2 OCPU/12 GB! Waiting for RUNNING...")

        state = wait_until_running(compute, inst.id)

        if state in ("TERMINATED", "TERMINATING"):
            log(f"Instance went to {state}. Retrying.")
            continue

        if state != "RUNNING":
            log(
                f"Instance is not ready yet (last state: {state}). "
                "A later run will check again."
            )
            return

        log(
            "SUCCESS: 2 OCPU/12 GB instance is RUNNING. "
            "Open Oracle Cloud Console for connection details."
        )

        set_github_output("done", "true")
        return

    log(
        f"No capacity during this run ({attempt} attempt(s)). "
        "Next scheduled run will retry."
    )


def main():
    try:
        run()

    except oci.exceptions.ServiceError as err:
        hint = ""

        if err.status in (401, 404):
            hint = (
                " (check OCI_USER_OCID / OCI_TENANCY_OCID / "
                "OCI_FINGERPRINT / OCI_PRIVATE_KEY and policies)"
            )

        fail(describe_error(err) + hint)

    except oci.exceptions.InvalidConfig as err:
        fields = (
            err.args[0]
            if err.args and isinstance(err.args[0], dict)
            else {}
        )

        fail(
            "Invalid OCI config, check these secrets: "
            f"{', '.join(fields) or 'unknown'}"
        )

    except Exception as err:
        fail(f"{type(err).__name__}: {err}")


if __name__ == "__main__":
    main()
