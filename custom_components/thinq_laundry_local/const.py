"""Names and numbers used in more than one place."""

DOMAIN = "thinq_laundry_local"
CLOUD_DOMAIN = "lg_thinq"  # Home Assistant's own LG integration, which goes through LG's cloud

CONF_SERVER = "server"
CONF_PORT = "port"
CONF_MACHINES = "machines"

DEFAULT_PORT = 8886  # 8883 is often taken by an MQTT broker
SETUP_HOST = "common.lgthinq.com"  # built into the machines
SETUP_PORT = 443
BROKER_PORT = 8883  # LG's

# LG's servers by region, for machines whose traffic a router redirects to us. They are told LG's own names, so they store
# nothing that keeps them from going back.
BROKERS = {
    "aic": "a3phael99lf879.iot.us-west-2.amazonaws.com",
    "eic": "a3phael99lf879.iot.eu-west-1.amazonaws.com",
    "kic": "common.iot.kic.lgthinq.com",
}

SETUP_MINUTES = 60  # how long the setup port stays open
OFFLINE_AFTER = 120  # seconds without a connection before the readings are unavailable
OFFLINE_NOTICE = 3600  # seconds before Repairs says so
