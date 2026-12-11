#!@PYTHON@ -tt

import atexit
import logging
import sys
import time

import requests
from requests.adapters import HTTPAdapter
from requests.packages.urllib3.util.retry import Retry

sys.path.append("@FENCEAGENTSLIBDIR@")
from fencing import *
from fencing import fail, run_delay
from fencing import EC_BAD_ARGS, EC_GENERIC_ERROR, EC_LOGIN_DENIED, EC_TIMED_OUT


DEFAULT_API_PORT = "80"
DEFAULT_POWER_TIMEOUT = 180
JOB_POLL_INTERVAL = 5
MAX_RETRIES = 3

TOKEN_HEADERS = ("Http-Metadata-Token", "X-SmartX-Token")
POWER_STATES = {
    "running": "on",
    "stopped": "off",
    "force_stopped": "off",
    "suspended": "on",  # A paused QEMU guest is still powered on.
    "unknown": "unknown",
    "error": "unknown",
    "migrating": "unknown",
    "storage_migrating": "unknown",
    "storage_migration_failed": "unknown",
    "rebuilding": "unknown",
}


class ElfVirtClientException(Exception):
    pass


class ElfVirtAuthException(ElfVirtClientException):
    pass


class ElfVirtTimeoutException(ElfVirtClientException):
    pass


class ElfVirtClient:
    def __init__(self, host, username, password, api_port=DEFAULT_API_PORT,
                 use_ssl=False, verify=True, request_timeout=30):
        self.host = host
        self.username = username
        self.password = password
        self.api_port = api_port
        self.use_ssl = use_ssl
        self.verify = verify
        self.request_timeout = request_timeout
        self.token = None
        self.session = requests.Session()

        retry_strategy = Retry(
            total=MAX_RETRIES,
            backoff_factor=1,
            status_forcelist=[429, 500, 502, 503, 504],
        )
        adapter = HTTPAdapter(max_retries=retry_strategy)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)

    @property
    def base_url(self):
        protocol = "https" if self.use_ssl else "http"
        return "{}://{}:{}".format(protocol, self.host, self.api_port)

    def _headers(self):
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if self.token:
            for header in TOKEN_HEADERS:
                headers[header] = self.token
        return headers

    def _request(self, method, path, **kwargs):
        url = "{}{}".format(self.base_url, path)
        kwargs.setdefault("timeout", self.request_timeout)
        kwargs.setdefault("verify", self.verify)
        kwargs.setdefault("headers", self._headers())

        try:
            logging.debug("Sending %s request to %s", method, url)
            response = self.session.request(method, url, **kwargs)
        except requests.exceptions.SSLError as err:
            logging.error("Secure connection failed: %s", err)
            raise ElfVirtClientException("Secure connection failed") from err
        except requests.exceptions.Timeout as err:
            logging.error("API request timed out: %s", err)
            raise ElfVirtTimeoutException("API request timed out") from err
        except requests.exceptions.RequestException as err:
            logging.error("API request failed: %s", err)
            raise ElfVirtClientException("API request failed") from err

        if response.status_code in (401, 403):
            raise ElfVirtAuthException("Authentication failed")

        try:
            response.raise_for_status()
        except requests.exceptions.RequestException as err:
            logging.error("API call returned status code %s: %s",
                          response.status_code, response.text)
            raise ElfVirtClientException("API call failed") from err

        try:
            payload = response.json()
        except ValueError as err:
            logging.error("API returned non-JSON response: %s", response.text)
            raise ElfVirtClientException("Invalid JSON response") from err

        ec = payload.get("ec")
        if ec and ec not in ("EOK", "UOK"):
            logging.error("API returned error %s: %s", ec, payload.get("error"))
            raise ElfVirtClientException("API returned error {}".format(ec))

        return payload

    @staticmethod
    def _payload_data(payload):
        if isinstance(payload, dict) and "data" in payload:
            return payload["data"]
        return payload

    @staticmethod
    def _extract_token(payload):
        if not isinstance(payload, dict):
            return None
        if payload.get("token"):
            return payload["token"]
        data = payload.get("data")
        if isinstance(data, dict):
            return data.get("token")
        return None

    @staticmethod
    def _extract_entities(payload):
        data = ElfVirtClient._payload_data(payload)
        if isinstance(data, dict):
            if isinstance(data.get("entities"), list):
                return data["entities"]
            if isinstance(data.get("vms"), list):
                return data["vms"]
        if isinstance(data, list):
            return data
        return []

    def login(self):
        payload = self._request(
            "POST",
            "/api/v3/sessions",
            json={"username": self.username, "password": self.password},
        )
        token = self._extract_token(payload)
        if not token:
            raise ElfVirtAuthException("Authentication token not found")
        self.token = token

    def validate(self):
        self.list_vms(limit=1)

    def list_vms(self, name_filter=None, limit=None):
        path = "/api/v2/vms"
        if limit is not None:
            path = "{}?count={}".format(path, limit)

        payload = self._request("GET", path)
        vms = self._extract_entities(payload)
        if name_filter:
            vms = [vm for vm in vms if name_filter in vm.get("vm_name", "")]
        return vms

    def search_vms(self, vm_name, limit=100):
        payload = self._request(
            "GET",
            "/api/v2/resources",
            params={"type": "KVM_VM", "value": vm_name, "limit": limit},
        )
        return self._extract_entities(payload)

    def get_vm(self, vm_uuid):
        payload = self._request("GET", "/api/v2/vms/{}".format(vm_uuid))
        return self._payload_data(payload)

    def find_vm_by_name(self, vm_name):
        matches = [vm for vm in self.search_vms(vm_name) if vm.get("vm_name") == vm_name]
        if not matches:
            raise ElfVirtClientException("VM '{}' was not found".format(vm_name))
        if len(matches) > 1:
            raise ElfVirtClientException("VM name '{}' is not unique".format(vm_name))
        return matches[0]

    def resolve_vm(self, vm_name=None, vm_uuid=None):
        if vm_uuid:
            return self.get_vm(vm_uuid)
        if vm_name:
            return self.find_vm_by_name(vm_name)
        raise ValueError("VM name or UUID is required")

    def get_power_state(self, vm_name=None, vm_uuid=None):
        vm = self.resolve_vm(vm_name=vm_name, vm_uuid=vm_uuid)
        status = vm.get("status")
        if status not in POWER_STATES:
            logging.error("Unknown ElfVirt VM status: %s", status)
            return "unknown"
        return POWER_STATES[status]

    def submit_vm_action(self, vm_uuid, action):
        if action == "on":
            path = "/api/v2/vms/{}/start".format(vm_uuid)
            body = {}
        elif action == "off":
            path = "/api/v2/vms/{}/stop".format(vm_uuid)
            body = {"force": True}
        elif action == "reboot":
            path = "/api/v2/vms/{}/reboot".format(vm_uuid)
            body = {"force": True}
        else:
            raise ValueError("Unsupported action '{}'".format(action))

        payload = self._request("POST", path, json=body)
        data = self._payload_data(payload)
        if isinstance(data, dict):
            job_id = data.get("job_id")
        else:
            job_id = None
        if not job_id:
            raise ElfVirtClientException("Job ID not found in action response")
        return job_id

    def _wait_job_done(self, job_id, timeout):
        timeout = int(timeout) or DEFAULT_POWER_TIMEOUT
        deadline = time.monotonic() + timeout

        while time.monotonic() < deadline:
            payload = self._request("GET", "/api/v2/jobs/{}".format(job_id))
            data = self._payload_data(payload)
            job = data.get("job", data) if isinstance(data, dict) else {}
            state = job.get("state")

            if state == "done":
                return
            if state == "failed":
                raise ElfVirtClientException("Job {} failed".format(job_id))

            logging.debug("Job %s is %s, waiting", job_id, state)
            time.sleep(JOB_POLL_INTERVAL)

        raise ElfVirtTimeoutException("Job {} timed out".format(job_id))

    def set_power_state(self, vm_name=None, vm_uuid=None, power_state="off",
                        timeout=DEFAULT_POWER_TIMEOUT):
        vm = self.resolve_vm(vm_name=vm_name, vm_uuid=vm_uuid)
        resolved_uuid = vm.get("uuid")
        if not resolved_uuid:
            raise ElfVirtClientException("VM UUID not found")

        current_power_state = self.get_power_state(vm_uuid=resolved_uuid)
        if current_power_state == power_state:
            logging.debug("VM %s is already %s", resolved_uuid, power_state)
            return

        job_id = self.submit_vm_action(resolved_uuid, power_state)
        self._wait_job_done(job_id, timeout)

    def power_cycle_vm(self, vm_name=None, vm_uuid=None,
                       timeout=DEFAULT_POWER_TIMEOUT):
        vm = self.resolve_vm(vm_name=vm_name, vm_uuid=vm_uuid)
        resolved_uuid = vm.get("uuid")
        if not resolved_uuid:
            raise ElfVirtClientException("VM UUID not found")

        job_id = self.submit_vm_action(resolved_uuid, "reboot")
        self._wait_job_done(job_id, timeout)


def connect(options):
    host = options["--ip"]
    username = options["--username"]
    password = options["--password"]
    api_port = options.get("--ipport", DEFAULT_API_PORT)
    # check_input sets --ssl for both TLS modes. CLI flags have value "",
    # while stdin booleans have value "1" or "0".
    use_ssl = options.get("--ssl", "0") != "0"
    verify = options.get("--ssl-insecure", "0") == "0"

    if not verify:
        requests.packages.urllib3.disable_warnings()

    client = ElfVirtClient(
        host=host,
        username=username,
        password=password,
        api_port=api_port,
        use_ssl=use_ssl,
        verify=verify,
    )

    try:
        client.login()
        client.validate()
    except ElfVirtAuthException as err:
        logging.error("Login to ElfVirt failed: %s", err)
        fail(EC_LOGIN_DENIED)
    except ElfVirtTimeoutException as err:
        logging.error("Connection to ElfVirt timed out: %s", err)
        fail(EC_TIMED_OUT)
    except ElfVirtClientException as err:
        logging.error("Connection to ElfVirt failed: %s", err)
        fail(EC_GENERIC_ERROR)

    return client


def get_list(client, options):
    try:
        name_filter = options.get("--filter")
        if name_filter:
            vms = client.search_vms(name_filter)
        else:
            vms = client.list_vms()
    except ElfVirtClientException as err:
        logging.error("Failed to list VMs: %s", err)
        fail(EC_GENERIC_ERROR)

    outlets = {}
    for vm in vms:
        vm_name = vm.get("vm_name")
        vm_uuid = vm.get("uuid")
        status = vm.get("status")
        if not vm_name:
            continue
        outlets[vm_name] = (vm_uuid or "", POWER_STATES.get(status, "unknown"))
    return outlets


def get_power_status(client, options):
    try:
        return client.get_power_state(vm_name=options["--plug"])
    except ElfVirtClientException as err:
        logging.error("Failed to get VM power state: %s", err)
        fail(EC_GENERIC_ERROR)
    except ValueError as err:
        logging.error("%s", err)
        fail(EC_BAD_ARGS)


def set_power_status(client, options):
    action = options["--action"].lower()
    timeout = options.get("--power-timeout", DEFAULT_POWER_TIMEOUT)

    try:
        client.set_power_state(
            vm_name=options["--plug"],
            power_state=action,
            timeout=timeout,
        )
    except ElfVirtTimeoutException as err:
        logging.error("%s", err)
        fail(EC_TIMED_OUT)
    except ElfVirtClientException as err:
        logging.error("%s", err)
        fail(EC_GENERIC_ERROR)
    except ValueError as err:
        logging.error("%s", err)
        fail(EC_BAD_ARGS)


def power_cycle(client, options):
    timeout = options.get("--power-timeout", DEFAULT_POWER_TIMEOUT)

    try:
        client.power_cycle_vm(vm_name=options["--plug"], timeout=timeout)
        return True
    except ElfVirtTimeoutException as err:
        logging.error("%s", err)
        fail(EC_TIMED_OUT)
    except ElfVirtClientException as err:
        logging.error("%s", err)
        fail(EC_GENERIC_ERROR)
    except ValueError as err:
        logging.error("%s", err)
        fail(EC_BAD_ARGS)


def define_new_opts():
    all_opt["filter"] = {
        "getopt": ":",
        "longopt": "filter",
        "help": "--filter=[filter]              Filter VM list by VM name substring",
        "required": "0",
        "shortdesc": "Filter VM list by VM name substring",
        "order": 2,
    }


def main():
    device_opt = [
        "ipaddr",
        "ipport",
        "login",
        "passwd",
        "port",
        "ssl",
        "ssl_insecure",
        "filter",
        "method",
        "disable_timeout",
        "power_timeout",
    ]

    atexit.register(atexit_handler)
    define_new_opts()

    all_opt["ipport"]["default"] = DEFAULT_API_PORT
    all_opt["power_timeout"]["default"] = str(DEFAULT_POWER_TIMEOUT)

    options = check_input(device_opt, process_input(device_opt))

    docs = {}
    docs["shortdesc"] = "Fence agent for ElfVirt KVM virtual machines"
    docs["longdesc"] = """fence_elfvirt is a Power Fencing agent for \
virtual machines running on the ElfVirt KVM virtualization platform."""
    docs["vendorurl"] = "https://www.smartx.com"
    show_docs(options, docs)
    run_delay(options)

    client = connect(options)
    result = fence_action(
        client,
        options,
        set_power_status,
        get_power_status,
        get_list,
        reboot_cycle_fn=power_cycle,
    )

    sys.exit(result)


if __name__ == "__main__":
    main()
