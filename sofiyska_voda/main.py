
import json
import logging
import time
import re
import os
import threading
import requests
import paho.mqtt.client as mqtt
import signal

from datetime import datetime, timezone, timedelta
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

VERSION = "0.1.10"
BASE_URL = "https://www.sofiyskavoda.bg"
REPORTS_URL = f"{BASE_URL}/cp/consumption-reports"

MQTT_PREFIX = "sofiyska_voda"
DISCOVERY_PREFIX = "homeassistant"

refresh_event = threading.Event()
shutdown_event = threading.Event()


def handle_shutdown(signum, frame):
    shutdown_event.set()
    refresh_event.set()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)

logger = logging.getLogger("sofiyska_voda")


def load_config():
    with open("/data/options.json", encoding="utf-8") as file:
        return json.load(file)


def parse_reporting_period(html, account):
    soup = BeautifulSoup(html, "html.parser")

    for row in soup.select("table tbody tr"):
        account_link = row.select_one(
            f'a[href$="/customer-accounts/{account}/readings"]'
        )

        if not account_link:
            continue

        cell = row.select_one(
            'td[data-title="Период за подаване на самоотчет:"]'
        )

        if not cell:
            return None

        dates = re.findall(
            r"\d{2}\.\d{2}\.\d{4}",
            cell.get_text(" ", strip=True)
        )

        if len(dates) != 2:
            return None

        disabled = any(
            "Самоотчет" in element.get_text(strip=True)
            for element in row.select(
                ".disabledButton, [disabled], "
                '[aria-disabled="true"]'
            )
        )

        return {
            "start": datetime.strptime(
                dates[0], "%d.%m.%Y"
            ).date().isoformat(),
            "end": datetime.strptime(
                dates[1], "%d.%m.%Y"
            ).date().isoformat(),
            "button_disabled": disabled
        }

    return None


def parse_readings(html):
    soup = BeautifulSoup(html, "html.parser")
    readings = []

    for row in soup.select("table.invoices-table tbody tr"):
        record = {}

        for cell in row.select("td[data-title]"):
            title = cell["data-title"].rstrip(":")
            values = list(cell.stripped_strings)

            if values:
                record[title] = values[-1]

        if "Дата на отчет" in record:
            readings.append(record)

    readings.sort(
        key=lambda r: datetime.strptime(
            r["Дата на отчет"], "%d.%m.%Y"
        ),
        reverse=True
    )

    return readings



def fetch_data(config):
    session_file = "/data/browser_session.json"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)

        try:
            if os.path.isfile(session_file):
                try:
                    logger.info("Restoring saved browser session...")
                    context = browser.new_context(
                        storage_state=session_file
                    )
                except Exception:
                    logger.warning("Unable to restore session.")
                    context = browser.new_context()
            else:
                context = browser.new_context()

            page = context.new_page()

            logger.info("Opening reports page...")
            page.goto(REPORTS_URL, timeout=60000)

            form = page.locator("form.js-validate__login")

            if form.count():
                logger.info("Authentication required.")

                form.locator('input[name="email"]').fill(
                    config["email"]
                )

                form.locator('input[name="password"]').fill(
                    config["password"]
                )

                logger.info("Logging in...")

                with page.expect_navigation(
                    wait_until="load",
                    timeout=30000
                ):
                    form.locator('button[type="submit"]').click()

                page.goto(REPORTS_URL, timeout=60000)

                if page.locator("form.js-validate__login").count():
                    raise RuntimeError("Login unsuccessful")

                logger.info("Login successful!")

            else:
                logger.info("Checking existing session...")

            account = config["customer_account"]

            period = parse_reporting_period(
                page.content(), account
            )

            if not period:
                raise RuntimeError("Reporting period not found")

            logger.info("Authenticated session confirmed.")

            logger.info(
                "Reporting period: %s - %s",
                period["start"], period["end"]
            )

            readings_url = (
                f"{BASE_URL}/cp/customer-accounts/"
                f"{account}/readings"
            )

            logger.info("Fetching reading history...")
            page.goto(readings_url, timeout=60000)

            readings = parse_readings(page.content())

            if not readings:
                raise RuntimeError("No readings found")

            latest = readings[0]

            registered_meter = latest["Водомер"]
            meter_match = (
                registered_meter == config["meter_serial"]
            )

            if not meter_match:
                logger.warning("Meter serial mismatch")

            data = {
                "last_reading": float(
                    latest["Настоящ отчет (в куб.м.)"]
                    .replace(",", ".")
                ),
                "previous_reading": float(
                    latest["Стар отчет (в куб.м.)"]
                    .replace(",", ".")
                ),
                "consumption": float(
                    latest["Консумация (в куб.м.)"]
                    .replace(",", ".")
                ),
                "last_reading_date": datetime.strptime(
                    latest["Дата на отчет"], "%d.%m.%Y"
                ).date().isoformat(),
                "reading_type": latest["Вид отчет"],
                "registered_meter": registered_meter,
                "reporting_start": period["start"],
                "reporting_end": period["end"],
                "reporting_available": (
                    "OFF" if period["button_disabled"] else "ON"
                ),
                "meter_match": "ON" if meter_match else "OFF"
            }

            try:
                session_state = context.storage_state()
                temp_file = session_file + ".tmp"

                fd = os.open(
                    temp_file,
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                    0o600
                )

                with os.fdopen(fd, "w", encoding="utf-8") as file:
                    os.fchmod(file.fileno(), 0o600)
                    json.dump(session_state, file)

                os.replace(temp_file, session_file)

                logger.info("Browser session saved.")

            except Exception:
                logger.warning("Unable to save browser session.")

            return data

        finally:
            browser.close()



def connect_mqtt():
    token = os.environ["SUPERVISOR_TOKEN"]

    response = requests.get(
        "http://supervisor/services/mqtt",
        headers={"Authorization": f"Bearer {token}"},
        timeout=10
    )

    response.raise_for_status()
    data = response.json()["data"]

    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id="sofiyska_voda"
    )

    if data.get("username"):
        client.username_pw_set(
            data["username"],
            data.get("password")
        )

    client.will_set(
        f"{MQTT_PREFIX}/availability",
        "offline",
        qos=1,
        retain=True
    )

    def on_connect(client, userdata, flags,
                   reason_code, properties):

        if reason_code == 0:
            logger.info("MQTT connection successful!")

            client.subscribe(
                f"{MQTT_PREFIX}/refresh",
                qos=1
            )

            client.publish(
                f"{MQTT_PREFIX}/availability",
                "online",
                qos=1,
                retain=True
            )

        else:
            logger.error(
                "MQTT connection failed: %s",
                reason_code
            )

    def on_message(client, userdata, message):
        if (
            message.topic == f"{MQTT_PREFIX}/refresh"
            and message.payload == b"PRESS"
            and not message.retain
        ):
            logger.info("Manual refresh requested.")
            refresh_event.set()

    client.on_connect = on_connect
    client.on_message = on_message

    client.connect(
        data["host"],
        int(data["port"]),
        60
    )

    client.loop_start()

    for _ in range(50):
        if client.is_connected():
            return client
        time.sleep(0.2)

    client.loop_stop()
    raise RuntimeError("MQTT connection timeout")


def publish(client, topic, payload):
    result = client.publish(
        topic,
        payload,
        qos=1,
        retain=True
    )

    result.wait_for_publish(timeout=10)

    if not result.is_published():
        raise RuntimeError("MQTT publish timeout")


def publish_discovery(client):
    device = {
        "identifiers": ["sofiyska_voda"],
        "name": "Sofiyska Voda",
        "manufacturer": "Sofiyska Voda",
        "model": "Customer Portal",
        "sw_version": VERSION
    }

    entities = [
        ("sensor", "last_reading", "Last reading",
         {"device_class": "water",
          "unit_of_measurement": "m³"}),

        ("sensor", "previous_reading", "Previous reading",
         {"device_class": "water",
          "unit_of_measurement": "m³"}),

        ("sensor", "consumption", "Consumption",
         {"device_class": "water",
          "unit_of_measurement": "m³"}),

        ("sensor", "last_reading_date", "Last reading date",
         {"device_class": "date"}),

        ("sensor", "reading_type", "Reading type",
         {"icon": "mdi:clipboard-text"}),

        ("sensor", "registered_meter", "Registered meter",
         {"icon": "mdi:water-pump"}),

        ("sensor", "reporting_start", "Reporting start",
         {"device_class": "date"}),

        ("sensor", "reporting_end", "Reporting end",
         {"device_class": "date"}),

        ("binary_sensor", "reporting_available",
         "Reporting available",
         {"icon": "mdi:calendar-check"}),

        ("binary_sensor", "meter_match", "Meter match",
         {"icon": "mdi:check-decagram"})
    ]

    for component, key, name, extra in entities:
        payload = {
            "name": name,
            "unique_id": f"sofiyska_voda_{key}",
            "state_topic": f"{MQTT_PREFIX}/state",
            "value_template": "{{ value_json." + key + " }}",
            "availability_topic": f"{MQTT_PREFIX}/availability",
            "device": device
        }

        payload.update(extra)

        publish(
            client,
            f"{DISCOVERY_PREFIX}/{component}/"
            f"sofiyska_voda/{key}/config",
            json.dumps(payload)
        )

    diagnostics = [
        ("sensor", "last_successful_update",
         "Last successful update",
         {"device_class": "timestamp"}),

        ("sensor", "next_update", "Next update",
         {"device_class": "timestamp"}),

        ("binary_sensor", "connection_status",
         "Connection status",
         {"device_class": "connectivity"})
    ]

    for component, key, name, extra in diagnostics:
        payload = {
            "name": name,
            "unique_id": f"sofiyska_voda_{key}",
            "state_topic": f"{MQTT_PREFIX}/{key}",
            "availability_topic": f"{MQTT_PREFIX}/availability",
            "entity_category": "diagnostic",
            "device": device
        }

        payload.update(extra)

        publish(
            client,
            f"{DISCOVERY_PREFIX}/{component}/"
            f"sofiyska_voda/{key}/config",
            json.dumps(payload)
        )

    button = {
        "name": "Refresh",
        "unique_id": "sofiyska_voda_refresh",
        "command_topic": f"{MQTT_PREFIX}/refresh",
        "payload_press": "PRESS",
        "availability_topic": f"{MQTT_PREFIX}/availability",
        "entity_category": "config",
        "icon": "mdi:refresh",
        "retain": False,
        "device": device
    }

    publish(
        client,
        f"{DISCOVERY_PREFIX}/button/"
        "sofiyska_voda/refresh/config",
        json.dumps(button)
    )

    logger.info("MQTT Discovery published.")



def main():
    logger.info("Sofiyska Voda App v%s", VERSION)

    signal.signal(signal.SIGTERM, handle_shutdown)
    signal.signal(signal.SIGINT, handle_shutdown)

    config = load_config()

    if not config.get("email") or not config.get("password"):
        logger.error("Please configure email and password.")
        return

    client = None

    try:
        client = connect_mqtt()
        publish_discovery(client)

        publish(
            client,
            f"{MQTT_PREFIX}/connection_status",
            "OFF"
        )

        interval = int(config["update_interval"])

        while not shutdown_event.is_set():
            refresh_event.clear()

            if shutdown_event.is_set():
                break

            try:
                data = fetch_data(config)

                if shutdown_event.is_set():
                    break

                publish(
                    client,
                    f"{MQTT_PREFIX}/state",
                    json.dumps(data)
                )

                publish(
                    client,
                    f"{MQTT_PREFIX}/last_successful_update",
                    datetime.now(timezone.utc).isoformat()
                )

                publish(
                    client,
                    f"{MQTT_PREFIX}/connection_status",
                    "ON"
                )

                logger.info(
                    "Water meter data published to MQTT."
                )

            except Exception as error:
                if shutdown_event.is_set():
                    break

                logger.error(
                    "Update failed: %s",
                    type(error).__name__
                )

                try:
                    publish(
                        client,
                        f"{MQTT_PREFIX}/connection_status",
                        "OFF"
                    )
                except Exception:
                    logger.warning("Unable to publish status.")

            if shutdown_event.is_set():
                break

            next_update = (
                datetime.now(timezone.utc)
                + timedelta(seconds=interval)
            )

            try:
                publish(
                    client,
                    f"{MQTT_PREFIX}/next_update",
                    next_update.isoformat()
                )
            except Exception:
                logger.warning("Unable to publish next update.")

            logger.info(
                "Next update in %s seconds.", interval
            )

            refresh_event.wait(timeout=interval)

    finally:
        logger.info("Shutdown requested.")

        if client is not None:
            try:
                if client.is_connected():
                    publish(
                        client,
                        f"{MQTT_PREFIX}/availability",
                        "offline"
                    )

                    logger.info(
                        "MQTT availability set to offline."
                    )

            except Exception:
                logger.warning(
                    "Unable to publish offline status."
                )

            finally:
                client.disconnect()
                client.loop_stop()
                logger.info("MQTT disconnected.")

        logger.info("Sofiyska Voda App stopped successfully.")


if __name__ == "__main__":
    main()

