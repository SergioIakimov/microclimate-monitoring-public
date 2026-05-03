import logging
import time
from dataclasses import dataclass
from typing import Dict, List, Optional

import yaml
from prometheus_client import Gauge, start_http_server
from pysnmp.hlapi import (
    SnmpEngine,
    CommunityData,
    UdpTransportTarget,
    ContextData,
    ObjectType,
    ObjectIdentity,
    getCmd,
)


# ============================================================
# Defaults
# ============================================================

DEFAULT_POLL_INTERVAL = 10
DEFAULT_METRICS_PORT = 9551

DEFAULT_SNMP_COMMUNITY = "public"
DEFAULT_SNMP_PORT = 161
DEFAULT_SNMP_TIMEOUT = 2
DEFAULT_SNMP_RETRIES = 1


# ============================================================
# Prometheus metrics
# ============================================================

SNMP_VALUE_GAUGE = Gauge(
    "monigear_nvoc_value",
    "Monigear NVOC SNMP point value",
    ["device", "ip", "point"],
)

SNMP_DEVICE_UP_GAUGE = Gauge(
    "monigear_nvoc_up",
    "SNMP communication status: 1 = up, 0 = down",
    ["device", "ip"],
)

SNMP_POINT_UP_GAUGE = Gauge(
    "monigear_nvoc_point_up",
    "SNMP point read status: 1 = successful, 0 = failed",
    ["device", "ip", "point"],
)

SNMP_SCRAPE_DURATION_GAUGE = Gauge(
    "monigear_nvoc_scrape_duration_seconds",
    "Time spent polling one SNMP device",
    ["device", "ip"],
)


# ============================================================
# Data classes
# ============================================================

@dataclass(frozen=True)
class SnmpPoint:
    """
    One SNMP point.

    Attributes:
        name: Logical point name used in Prometheus label.
        oid: SNMP OID.
        scale: Optional multiplier applied to raw SNMP value.
        description: Human-readable point description.
    """
    name: str
    oid: str
    scale: float = 1.0
    description: str = ""


@dataclass(frozen=True)
class SnmpDevice:
    """
    One SNMP device.

    Attributes:
        name: Logical device name.
        ip: Device IP address.
        points: List of SNMP points to poll.
    """
    name: str
    ip: str
    points: List[SnmpPoint]


@dataclass(frozen=True)
class SnmpSettings:
    """
    Global SNMP settings.

    Attributes:
        community: SNMP community string.
        port: SNMP UDP port.
        timeout: SNMP timeout in seconds.
        retries: SNMP retry count.
    """
    community: str
    port: int
    timeout: int
    retries: int


@dataclass
class MonigearSnmpExporter:
    """
    Prometheus exporter for Monigear / Wangkong NVOC SNMP devices.
    """
    devices: List[SnmpDevice]
    snmp_settings: SnmpSettings
    poll_interval: int
    metrics_port: int

    def collect(self) -> None:
        """
        Poll all configured SNMP devices once.
        """
        for device in self.devices:
            self._poll_device(device)

    def _poll_device(self, device: SnmpDevice) -> None:
        """
        Poll one SNMP device.
        """
        start_time = time.time()
        successful_points = 0

        for point in device.points:
            try:
                raw_value = snmp_get_value(
                    ip=device.ip,
                    oid=point.oid,
                    settings=self.snmp_settings,
                )

                value = raw_value * point.scale

                SNMP_VALUE_GAUGE.labels(
                    device=device.name,
                    ip=device.ip,
                    point=point.name,
                ).set(value)

                SNMP_POINT_UP_GAUGE.labels(
                    device=device.name,
                    ip=device.ip,
                    point=point.name,
                ).set(1)

                successful_points += 1

            except Exception as exc:
                SNMP_POINT_UP_GAUGE.labels(
                    device=device.name,
                    ip=device.ip,
                    point=point.name,
                ).set(0)

                logging.warning(
                    "Failed to read device=%s ip=%s point=%s oid=%s error=%s",
                    device.name,
                    device.ip,
                    point.name,
                    point.oid,
                    exc,
                )

        duration = time.time() - start_time

        SNMP_SCRAPE_DURATION_GAUGE.labels(
            device=device.name,
            ip=device.ip,
        ).set(duration)

        if successful_points > 0:
            SNMP_DEVICE_UP_GAUGE.labels(
                device=device.name,
                ip=device.ip,
            ).set(1)

            logging.info(
                "Updated %s (%s): %s/%s points successful",
                device.name,
                device.ip,
                successful_points,
                len(device.points),
            )
        else:
            SNMP_DEVICE_UP_GAUGE.labels(
                device=device.name,
                ip=device.ip,
            ).set(0)

            logging.warning(
                "Device %s (%s) is down or returned no valid points",
                device.name,
                device.ip,
            )

    def run(self) -> None:
        """
        Start Prometheus HTTP server and run polling loop.
        """
        logging.info("Serving metrics on :%s", self.metrics_port)
        start_http_server(self.metrics_port)

        while True:
            self.collect()
            time.sleep(self.poll_interval)


# ============================================================
# SNMP helper
# ============================================================

def snmp_get_value(ip: str, oid: str, settings: SnmpSettings) -> float:
    """
    Read one SNMP OID and convert result to float.

    Args:
        ip: SNMP device IP address.
        oid: SNMP OID.
        settings: SNMP communication settings.

    Returns:
        SNMP value converted to float.

    Raises:
        RuntimeError: If SNMP communication fails.
        ValueError: If returned value cannot be converted to float.
    """
    iterator = getCmd(
        SnmpEngine(),
        CommunityData(settings.community, mpModel=1),  # SNMP v2c
        UdpTransportTarget(
            (ip, settings.port),
            timeout=settings.timeout,
            retries=settings.retries,
        ),
        ContextData(),
        ObjectType(ObjectIdentity(oid)),
    )

    error_indication, error_status, error_index, var_binds = next(iterator)

    if error_indication:
        raise RuntimeError(error_indication)

    if error_status:
        raise RuntimeError(error_status.prettyPrint())

    for var_bind in var_binds:
        value = var_bind[1]
        return float(value)

    raise RuntimeError("No SNMP value returned")


# ============================================================
# Config validation
# ============================================================

def validate_config(conf: dict) -> None:
    """
    Validate config.yaml structure.
    """
    if not isinstance(conf, dict):
        raise ValueError("Configuration root must be a mapping")

    if "devices" not in conf:
        raise ValueError("Missing required top-level config key: devices")

    if not isinstance(conf["devices"], dict) or not conf["devices"]:
        raise ValueError("Config key 'devices' must be a non-empty mapping")

    poll_interval = conf.get("poll_interval", DEFAULT_POLL_INTERVAL)
    metrics_port = conf.get("metrics_port", DEFAULT_METRICS_PORT)

    if not isinstance(poll_interval, int) or poll_interval <= 0:
        raise ValueError("poll_interval must be a positive integer")

    if not isinstance(metrics_port, int) or not (1 <= metrics_port <= 65535):
        raise ValueError("metrics_port must be between 1 and 65535")

    snmp_conf = conf.get("snmp", {})

    if not isinstance(snmp_conf, dict):
        raise ValueError("snmp must be a mapping")

    community = snmp_conf.get("community", DEFAULT_SNMP_COMMUNITY)
    port = snmp_conf.get("port", DEFAULT_SNMP_PORT)
    timeout = snmp_conf.get("timeout", DEFAULT_SNMP_TIMEOUT)
    retries = snmp_conf.get("retries", DEFAULT_SNMP_RETRIES)

    if not isinstance(community, str) or not community.strip():
        raise ValueError("snmp.community must be a non-empty string")

    if not isinstance(port, int) or not (1 <= port <= 65535):
        raise ValueError("snmp.port must be between 1 and 65535")

    if not isinstance(timeout, int) or timeout <= 0:
        raise ValueError("snmp.timeout must be a positive integer")

    if not isinstance(retries, int) or retries < 0:
        raise ValueError("snmp.retries must be zero or greater")

    for device_name, device_cfg in conf["devices"].items():
        if not isinstance(device_name, str) or not device_name:
            raise ValueError("Device names must be non-empty strings")

        if not isinstance(device_cfg, dict):
            raise ValueError(f"Device '{device_name}' config must be a mapping")

        if "ip" not in device_cfg:
            raise ValueError(f"Device '{device_name}' is missing required key: ip")

        if not isinstance(device_cfg["ip"], str) or not device_cfg["ip"].strip():
            raise ValueError(f"Device '{device_name}' has invalid ip value")

        if "points" not in device_cfg:
            raise ValueError(f"Device '{device_name}' is missing required key: points")

        if not isinstance(device_cfg["points"], dict) or not device_cfg["points"]:
            raise ValueError(f"Device '{device_name}' points must be a non-empty mapping")

        for point_name, point_cfg in device_cfg["points"].items():
            if not isinstance(point_name, str) or not point_name:
                raise ValueError(f"Device '{device_name}' has invalid point name")

            if not isinstance(point_cfg, dict):
                raise ValueError(
                    f"Device '{device_name}' point '{point_name}' config must be a mapping"
                )

            if "oid" not in point_cfg:
                raise ValueError(
                    f"Device '{device_name}' point '{point_name}' is missing oid"
                )

            if not isinstance(point_cfg["oid"], str) or not point_cfg["oid"].strip():
                raise ValueError(
                    f"Device '{device_name}' point '{point_name}' has invalid oid"
                )

            scale = point_cfg.get("scale", 1)

            if not isinstance(scale, (int, float)):
                raise ValueError(
                    f"Device '{device_name}' point '{point_name}' scale must be numeric"
                )


# ============================================================
# Config loading
# ============================================================

def load_config(path: str) -> MonigearSnmpExporter:
    """
    Load config.yaml and build exporter object.
    """
    with open(path, "r", encoding="utf-8") as file:
        conf = yaml.safe_load(file)

    if conf is None:
        raise ValueError("Configuration file is empty")

    validate_config(conf)

    snmp_conf = conf.get("snmp", {})

    snmp_settings = SnmpSettings(
        community=snmp_conf.get("community", DEFAULT_SNMP_COMMUNITY),
        port=snmp_conf.get("port", DEFAULT_SNMP_PORT),
        timeout=snmp_conf.get("timeout", DEFAULT_SNMP_TIMEOUT),
        retries=snmp_conf.get("retries", DEFAULT_SNMP_RETRIES),
    )

    devices: List[SnmpDevice] = []

    for device_name, device_cfg in conf["devices"].items():
        points: List[SnmpPoint] = []

        for point_name, point_cfg in device_cfg["points"].items():
            points.append(
                SnmpPoint(
                    name=point_name,
                    oid=point_cfg["oid"],
                    scale=float(point_cfg.get("scale", 1)),
                    description=point_cfg.get("description", ""),
                )
            )

        devices.append(
            SnmpDevice(
                name=device_name,
                ip=device_cfg["ip"],
                points=points,
            )
        )

    return MonigearSnmpExporter(
        devices=devices,
        snmp_settings=snmp_settings,
        poll_interval=conf.get("poll_interval", DEFAULT_POLL_INTERVAL),
        metrics_port=conf.get("metrics_port", DEFAULT_METRICS_PORT),
    )


# ============================================================
# Main
# ============================================================

def main() -> None:
    """
    Application entry point.
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    try:
        exporter = load_config("config.yaml")

        logging.info(
            "Loaded %s SNMP device(s), polling every %s seconds",
            len(exporter.devices),
            exporter.poll_interval,
        )

        exporter.run()

    except Exception:
        logging.exception("Exporter failed during startup")
        raise


if __name__ == "__main__":
    main()