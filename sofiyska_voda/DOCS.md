# Sofiyska Voda

## Configuration

| Option | Description |
|---|---|
| email | Customer portal email address |
| password | Customer portal password |
| customer_account | Customer account number |
| meter_serial | Registered water meter number |
| update_interval | Update interval in seconds (default: 3600) |

## MQTT Integration

The app automatically obtains MQTT connection settings
from Home Assistant Supervisor and registers its entities
using MQTT Discovery.

## Data Refresh

Data is refreshed automatically at the configured interval.
A manual refresh is available through the Refresh button.

## Diagnostics

- Connection status
- Last successful update
- Next scheduled update
- Water meter number verification

## Water Meter Submission

Currently under development.

Water meter readings will only be submitted after
explicit user confirmation.

## Troubleshooting

- Verify customer portal credentials.
- Verify customer account and water meter numbers.
- Ensure the MQTT broker is running.
- Check the app logs for errors.