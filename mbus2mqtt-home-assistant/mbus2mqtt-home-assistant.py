import hashlib
import json
import os
import paho.mqtt.client as mqtt
import re
import subprocess
import time
import xml.etree.ElementTree as ET
import sys
import socket
from datetime import datetime

socket.setdefaulttimeout(10)

# --- simple stdout logger (docker-friendly) ---
def log(msg, level="INFO"):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"{ts} [{level}] {msg}", flush=True)

# Function to generate a unique 8-character hash
def generate_unique_id(name, record_id):
    unique_string = f"{name}_{record_id}"
    hash_object = hashlib.md5(unique_string.encode())
    return hash_object.hexdigest()[:8]

# Function to execute system command and return output
def execute_command(mbus_request_cmd):
    log(f"executing: {mbus_request_cmd}", "MBUS")
    command = mbus_request_cmd.split()
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    stdout, stderr = process.communicate()

    if process.returncode != 0:
        err = stderr.decode(errors="replace").strip()
        log(f"FAILED rc={process.returncode}: {err}", "MBUS")
        sys.exit(1)

    if stderr:
        # Some tools write non-fatal info to stderr
        log(stderr.decode(errors="replace").strip(), "MBUS")

    log("command OK", "MBUS")
    return stdout.decode(errors="replace")

# Sanitize string to be a valid MQTT topic part
def sanitize_mqtt_topic(topic):
    return re.sub(r'[^a-zA-Z0-9_]', '_', topic)

def parse_and_map_data_record(unit_tag):
    log(f"unit_tag: {unit_tag}", "PARSE")

    # Default values
    description = unit = device_class = unit_prefix = None
    scaling_factor = 1.0

    # Mapping for device classes and unit prefixes
    device_class_mapping = {
        'kWh': ('energy', 'k', None),
        'm^3': ('volume', None, 'm³'),
        'W': ('power', None, None),
        'deg C': ('temperature', None, '°C'),
        'm^3/h': ('volume_flow_rate', None, 'm³/h'),
        'd': (None, None, None),
        'time & date': ('timestamp', None, None),
        # Add more mappings as needed
    }

    # Mapping for textual scaling factors
    scaling_factor_mapping = {
        'm': 0.001,   # milli
        'k': 1000,    # kilo
    }

    # Regex patterns
    pattern_full = re.compile(r"([\w\s]+?)\s*\(([\w\.\-]+)\s+([\w\s^/]+)\)")
    pattern_no_factor = re.compile(r"([\w\s]+?)(?=\s*\(|$)\s*(?:\(([^\r\n)]*)\))?")

    match_full = pattern_full.match(unit_tag)
    match_no_factor = pattern_no_factor.match(unit_tag)

    if match_full:
        description, factor_str, unit = match_full.groups()
        log(f"pattern_full factor_str={factor_str}", "PARSE")

        scaling_factor = scaling_factor_mapping.get(factor_str, 1.0)

        # Try to parse numeric factor if present (e.g. 1e-2, 100)
        if factor_str:
            try:
                scaling_factor *= float(factor_str)
            except ValueError:
                pass

        log(f"scaling_factor={scaling_factor}", "PARSE")

    elif match_no_factor:
        description, unit = match_no_factor.groups()
        log("pattern_no_factor", "PARSE")
    else:
        description = unit_tag
        log("no_pattern", "PARSE")

    # Strip extra spaces from unit
    unit = unit.strip() if unit else unit

    # Map to device class and unit prefix
    if unit in device_class_mapping:
        device_class, unit_prefix, unit_mapped = device_class_mapping[unit]
        unit = unit_mapped if unit_mapped is not None else unit

    log(
        f"mapped description={description!r} unit={unit!r} "
        f"scaling_factor={scaling_factor} device_class={device_class!r} unit_prefix={unit_prefix!r}",
        "PARSE",
    )

    return description, unit, scaling_factor, device_class, unit_prefix

# --- start ---
log("Starting mbus2mqtt by https://gitlab.com/uniqmf")

# Retrieve and validate environment variables
mqtt_host = os.getenv('MQTT_HOST')
device_name = os.getenv('DEVICE_NAME')
mbus_request_cmd = os.getenv('MBUS_REQUEST_CMD')
poll_interval = int(os.getenv("MBUS_POLL_INTERVAL", "60"))

if not mqtt_host or not device_name or not mbus_request_cmd:
    log("MQTT_HOST, DEVICE_NAME and MBUS_REQUEST_CMD environment variables are required.", "ERROR")
    sys.exit(1)

# Parse MQTT Host and Port
try:
    mqtt_host, mqtt_port = mqtt_host.split(':')
    mqtt_port = int(mqtt_port)
except ValueError:
    log("MQTT_HOST environment variable should be in format <fqdn/ipaddress>:<port>.", "ERROR")
    sys.exit(1)

# MQTT client setup + callbacks
log("creating client", "MQTT")
client = mqtt.Client()

def on_connect(client, userdata, flags, rc):
    log(f"on_connect rc={rc}", "MQTT")
    if rc == 0:
        log("connected OK", "MQTT")
    else:
        log("connect FAILED", "MQTT")

def on_disconnect(client, userdata, rc):
    log(f"disconnected rc={rc}", "MQTT")

client.on_connect = on_connect
client.on_disconnect = on_disconnect

log(f"connecting to {mqtt_host}:{mqtt_port}", "MQTT")
client.connect(mqtt_host, mqtt_port, 60)
client.loop_start()
log("loop_start()", "MQTT")

# Main function to process XML and publish MQTT messages
def process_xml(publish_discovery):
    log(f"process_xml publish_discovery={publish_discovery}", "MAIN")

    xml_data = execute_command(mbus_request_cmd)
    root = ET.fromstring(xml_data)

    # Extract manufacturer and product name
    slave_info = root.find('.//SlaveInformation')
    manufacturer = slave_info.find('Manufacturer').text if slave_info is not None else "Unknown Manufacturer"
    product_name = slave_info.find('ProductName').text if slave_info is not None else "Unknown Product"

    for data_record in root.findall('.//DataRecord'):
        record_id = int(data_record.get('id').strip())

        unit_element = data_record.find('Unit')
        scaling_factor = 1.0  # Default scaling factor

        if unit_element is None or not unit_element.text:
            continue

        unit_tag = unit_element.text
        description, unit, scaling_factor, device_class, unit_prefix = parse_and_map_data_record(unit_tag)

        value_element = data_record.find('Value')
        if value_element is None or not value_element.text:
            continue

        raw_value = value_element.text
        try:
            value = float(raw_value)
            if scaling_factor != 1.0:
                value *= scaling_factor
                value = round(value, 1)
            elif value.is_integer():
                value = int(value)
        except ValueError:
            value = raw_value  # keep original

        sensor_name = sanitize_mqtt_topic(f"{description}_{record_id}")
        sensor_unique_id = f"{device_name}_{generate_unique_id(sensor_name, record_id)}"

        if publish_discovery:
            discovery_topic = f"homeassistant/sensor/{device_name}/{sensor_unique_id}/config"
            discovery_payload = {
                "name": sensor_name,
                "uniq_id": sensor_unique_id,
                "state_topic": f"mbus/{device_name}/{sensor_name}",
                "value_template": "{{ value_json.value }}",
                "device_class": device_class,
                "unit_prefix": unit_prefix,
                "unit_of_measurement": unit,
                "suggested_display_precision": 1,
                "device": {
                    "identifiers": [generate_unique_id(device_name, 0)],
                    "name": device_name,
                    "manufacturer": manufacturer,
                    "model": product_name,
                },
            }
            log(f"publish discovery {discovery_topic}", "MQTT")
            client.publish(discovery_topic, json.dumps(discovery_payload), qos=1, retain=True)

        state_topic = f"mbus/{device_name}/{sensor_name}"
        state_payload = {"value": value}
        log(f"publish state {state_topic} value={value}", "MQTT")
        client.publish(state_topic, json.dumps(state_payload), qos=1, retain=True)

# Publish discovery messages only on startup
process_xml(publish_discovery=True)

# Loop to read XML and publish state messages every 60 seconds
while True:
    log(f"sleeping {poll_interval}s", "MAIN")
    time.sleep(poll_interval)
    process_xml(publish_discovery=False)

# (unreachable, but kept for completeness)
client.loop_stop()
client.disconnect()
