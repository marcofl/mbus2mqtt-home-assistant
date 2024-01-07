import hashlib
import json
import os
import paho.mqtt.client as mqtt
import re
import subprocess
import time
import xml.etree.ElementTree as ET

# Function to generate a unique 8-character hash
def generate_unique_id(name, record_id):
    unique_string = f"{name}_{record_id}"
    hash_object = hashlib.md5(unique_string.encode())
    return hash_object.hexdigest()[:8]

# Function to execute system command and return output
def execute_command(mbus_request_cmd):
    # Split the command string into a list
    command = mbus_request_cmd.split()
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    stdout, stderr = process.communicate()
    if process.returncode != 0:
        print(f"Error executing command: {stderr.decode().strip()}")
        sys.exit(1)
    return stdout.decode()

# Sanitize string to be a valid MQTT topic part
def sanitize_mqtt_topic(topic):
    return re.sub(r'[^a-zA-Z0-9_]', '_', topic)

# Retrieve and validate environment variables
mqtt_host = os.getenv('MQTT_HOST')
device_name = os.getenv('DEVICE_NAME')
mbus_request_cmd = os.getenv('MBUS_REQUEST_CMD')
if not mqtt_host or not device_name or not mbus_request_cmd:
    print("MQTT_HOST, DEVICE_NAME and MBUS_REQUEST_CMD environment variables are required.")
    sys.exit(1)

# Parse MQTT Host and Port
try:
    mqtt_host, mqtt_port = mqtt_host.split(':')
    mqtt_port = int(mqtt_port)
except ValueError:
    print("MQTT_HOST environment variable should be in format <fqdn/ipaddress>:<port>.")
    sys.exit(1)

# MQTT client setup
client = mqtt.Client()
client.connect(mqtt_host, mqtt_port, 60)
client.loop_start()

# Main function to process XML and publish MQTT messages
def process_xml(publish_discovery):
    xml_data = execute_command(mbus_request_cmd)
    root = ET.fromstring(xml_data)

    # Extract manufacturer and product name
    slave_info = root.find('.//SlaveInformation')
    manufacturer = slave_info.find('Manufacturer').text if slave_info is not None else "Unknown Manufacturer"
    product_name = slave_info.find('ProductName').text if slave_info is not None else "Unknown Product"

    for data_record in root.findall('.//DataRecord'):
        record_id = data_record.get('id')

        unit_element = data_record.find('Unit')
        if unit_element is not None and unit_element.text:
            unit_tag = unit_element.text

            # Check if the unit tag contains parentheses
            if ' (' in unit_tag:
                sensor_name, sensor_unit = unit_tag.split(' (', 1)
                sensor_unit = sensor_unit.rstrip(')')
            else:
                sensor_name = unit_tag
                sensor_unit = ""  # or some default value

            sensor_name = sanitize_mqtt_topic(f"{sensor_name}_{record_id}")

            sensor_unique_id = f"{device_name}_{generate_unique_id(sensor_name, record_id)}"
            value = sanitize_mqtt_topic(data_record.find('Value').text)

            if publish_discovery:
                # MQTT Discovery message
                discovery_topic = f"homeassistant/sensor/{device_name}/{sensor_unique_id}/config"
                discovery_payload = {
                    "name": sensor_name,
                    "uniq_id": sensor_unique_id,
                    "state_topic": f"mbus/{device_name}/{sensor_name}",
                    "value_template": "{{ value_json.value }}",
                    "device": {
                        "identifiers": [generate_unique_id(device_name, 0)],
                        "name": device_name,
                        "manufacturer": manufacturer,
                        "model": product_name,
                    }
                }
                client.publish(discovery_topic, json.dumps(discovery_payload), qos=1, retain=True)

            # State message
            value = sanitize_mqtt_topic(data_record.find('Value').text)
            state_topic = f"mbus/{device_name}/{sensor_name}"
            state_payload = {"value": value}
            client.publish(state_topic, json.dumps(state_payload), qos=1, retain=True)

# Publish discovery messages only on startup
process_xml(publish_discovery=True)

# Loop to read XML and publish state messages every 60 seconds
while True:
    process_xml(publish_discovery=False)
    time.sleep(60)

client.loop_stop()
client.disconnect()
