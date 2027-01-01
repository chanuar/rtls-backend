import math
import os


def _number(name: str, default: str, *, minimum: float = -math.inf, positive: bool = False) -> float:
    value = float(os.getenv(name, default))
    if not math.isfinite(value) or value < minimum or (positive and value <= 0):
        limit = " y > 0" if positive else f" y >= {minimum:g}" if math.isfinite(minimum) else ""
        raise ValueError(f"{name} debe tener un valor finito{limit}")
    return value


API_PORT = int(os.getenv("RTLS_API_PORT", "8000"))
MQTT_HOST = os.getenv("RTLS_MQTT_HOST", "localhost")
MQTT_PORT = int(os.getenv("RTLS_MQTT_PORT", "1883"))

TOPIC_REPORTS = os.getenv("RTLS_TOPIC_REPORTS", "rtls/reports")
TOPIC_RANGES = os.getenv("RTLS_TOPIC_RANGES", "rtls/ranges")
TOPIC_POSITIONS = os.getenv("RTLS_TOPIC_POSITIONS", "rtls/positions")
TOPIC_DIAGNOSTICS = os.getenv("RTLS_TOPIC_DIAGNOSTICS", "rtls/diagnostics")
TOPIC_HEALTH = os.getenv("RTLS_TOPIC_HEALTH", "rtls/health")

DATABASE_URL = os.getenv(
    "RTLS_DATABASE_URL",
    "postgresql://rtls:rtls@localhost:5432/rtls",
)

# Espera (s) desde la medida hasta cerrar una ronda con lo que hayan enviado los anchors
MERGE_WINDOW_S = _number("RTLS_MERGE_WINDOW_S", "0.06", positive=True)
# Un numero de ronda repetido dentro de este tiempo (s) es una retransmision
RANGE_WINDOW_S = _number("RTLS_RANGE_WINDOW_S", "2.0", positive=True)
# Adelanto máximo (s) de ts respecto al reloj del motor
MAX_FUTURE_S = _number("RTLS_MAX_FUTURE_S", "2.0", minimum=0)
MIN_ANCHORS = int(os.getenv("RTLS_MIN_ANCHORS", "3"))
# Altura del tag (m) con la que se crea la primera calibración; después manda la base de datos
TAG_HEIGHT = _number("RTLS_TAG_HEIGHT", "1.0")
if MIN_ANCHORS < 3:
    raise ValueError("RTLS_MIN_ANCHORS debe ser >= 3 para posicionar en 2D")
RANGE_HEIGHT_TOLERANCE = _number("RTLS_RANGE_HEIGHT_TOLERANCE", "0.1", minimum=0)
MAX_RMS = _number("RTLS_MAX_RMS", "1.0", positive=True)
# Dispersion transversal/longitudinal minima de los anchors activos (0 = en linea)
MIN_ANCHOR_SPREAD = _number("RTLS_MIN_ANCHOR_SPREAD", "0.08", positive=True)

KF_PROCESS_NOISE = _number("RTLS_KF_PROCESS_NOISE", "0.5", positive=True)   # m/s^1.5
KF_MEASUREMENT_NOISE = _number("RTLS_KF_MEAS_NOISE", "0.3", positive=True)  # m
# Desviaciones tipicas admitidas entre la medida y la posicion prevista
MAX_INNOVATION = _number("RTLS_MAX_INNOVATION", "4", positive=True)
# Tiempo (s) sin posicion aceptada tras el que la prediccion deja de vetar medidas
TRACK_TIMEOUT_S = _number("RTLS_TRACK_TIMEOUT_S", "1.5", positive=True)
