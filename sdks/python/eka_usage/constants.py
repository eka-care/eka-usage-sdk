SDK_VERSION = "0.3.0"
SDK_LANGUAGE = "python"

USAGE_TOPIC = "eka.usage.events"
USAGE_DLQ = "eka.usage.events.dlq"

ENV_KAFKA_BROKERS = "EKA_KAFKA_BROKERS"
ENV_KAFKA_LINGER_MS = "EKA_KAFKA_LINGER_MS"
ENV_KAFKA_BATCH_SIZE = "EKA_KAFKA_BATCH_SIZE"
ENV_KAFKA_COMPRESSION_TYPE = "EKA_KAFKA_COMPRESSION_TYPE"
ENV_KAFKA_ACKS = "EKA_KAFKA_ACKS"
ENV_KAFKA_RETRIES = "EKA_KAFKA_RETRIES"

DEFAULT_LINGER_MS = 50
DEFAULT_BATCH_SIZE = 65536
DEFAULT_COMPRESSION_TYPE = "lz4"
DEFAULT_ACKS = "1"
DEFAULT_RETRIES = 5

PRODUCTS = ("ekascribe", "mr_ai", "agent", "api", "webhooks", "emr_tools", "clinical_tools", "comms", "abdm", "assessments")

METRIC_TYPES = {
    "ekascribe": ("transcription_minute", "transcription_session"),
    "mr_ai": ("mr_record_upload", "mr_page_processed"),
    "agent": (
        "chat_session",
        "tool_call",
        "input_token",
        "output_token",
        "message",
        "cache_write_5m_token",
        "cache_write_1h_token",
        "cache_read_token",
    ),
    "api": ("api_call", "api_error"),
    "webhooks": ("webhook_push", "webhook_delivery_failed"),
    "emr_tools": ("tool_call",),
    "clinical_tools": ("tool_call",),
    "comms": ("sms", "whatsapp", "email"),
    "abdm": ("abha", "linking", "data_transfer"),
    "assessments": ("init",),
}

STATUSES = ("ok", "error")

# ---------------------------------------------------------------- Flexprice
# Agent token usage is mirrored to Flexprice (metering only) when configured.
# All three env vars are optional; missing values simply disable the feature.
ENV_FLEXPRICE_ENABLED = "EKA_FLEXPRICE_ENABLED"
ENV_FLEXPRICE_API_KEY = "EKA_FLEXPRICE_API_KEY"
ENV_EKA_ENV = "EKA_ENV"  # "prod" or "dev": picks the jugaad that sets up customers

# The API key decides the Flexprice environment; the host is the same for all.
FLEXPRICE_BASE_URL = "https://api.cloud.flexprice.io/v1"

# jugaad, per environment (internal calls only)
JUGAAD_BASE_URLS = {
    "prod": "https://jugaad.eka.care",
    "dev": "https://jugaad.dev.eka.care",
}

FLEXPRICE_PRODUCT = "agent"
FLEXPRICE_METRIC_TYPES = (
    "input_token",
    "output_token",
    "cache_write_5m_token",
    "cache_write_1h_token",
    "cache_read_token",
)
FLEXPRICE_EVENT_NAME = "agent_usage"
# The AI team records only input_token / output_token; cache usage rides in
# that event's metadata under these keys (each optional) and is sent to
# Flexprice as its own metric_type.
FLEXPRICE_TOKEN_METRIC_TYPES = ("input_token", "output_token")
FLEXPRICE_CACHE_METADATA_KEYS = {
    "cache_write_5m_tokens": "cache_write_5m_token",
    "cache_write_1h_tokens": "cache_write_1h_token",
    "cache_read_tokens": "cache_read_token",
}
# events held per workspace while jugaad has not confirmed its customer yet
FLEXPRICE_MAX_PENDING_PER_WORKSPACE = 5000
JUGAAD_METERING_CUSTOMER_PATH = "/onboarding/api/v1/flexprice/metering-customer/"

FLEXPRICE_FLUSH_INTERVAL_S = 1.0
FLEXPRICE_BATCH_SIZE = 100
FLEXPRICE_MAX_QUEUE = 10000
FLEXPRICE_HTTP_TIMEOUT_S = 5.0
FLEXPRICE_SETUP_RETRY_S = 60.0
