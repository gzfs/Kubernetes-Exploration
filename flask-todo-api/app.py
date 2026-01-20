import os
import random
import time
import logging
from flask import Flask, jsonify, request, g
from opentelemetry import trace, metrics
from opentelemetry._logs import set_logger_provider
from opentelemetry.instrumentation.flask import FlaskInstrumentor
from opentelemetry.instrumentation.requests import RequestsInstrumentor
from opentelemetry.instrumentation.logging import LoggingInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.sdk.resources import Resource

# =============================================================================
# RESOURCE ATTRIBUTES FOR MULTI-CLOUD IDENTIFICATION
# =============================================================================
# These can be set via environment variables for each cloud deployment
resource = Resource.create({
    # Service identification
    "service.name": os.getenv("OTEL_SERVICE_NAME", "flask-todo-api"),
    "service.version": os.getenv("SERVICE_VERSION", "1.0.0"),
    "service.instance.id": os.getenv("POD_NAME", "unknown"),

    # Cloud provider identification
    "cloud.provider": os.getenv("CLOUD_PROVIDER", "unknown"),  # aws, gcp, azure, minikube
    "cloud.region": os.getenv("CLOUD_REGION", "unknown"),      # us-east-1, europe-west1
    "cloud.availability_zone": os.getenv("CLOUD_ZONE", "unknown"),

    # Kubernetes identification
    "k8s.cluster.name": os.getenv("K8S_CLUSTER_NAME", "unknown"),
    "k8s.namespace.name": os.getenv("K8S_NAMESPACE", "default"),
    "k8s.pod.name": os.getenv("POD_NAME", "unknown"),
    "k8s.node.name": os.getenv("NODE_NAME", "unknown"),

    # Deployment identification
    "deployment.environment": os.getenv("DEPLOYMENT_ENV", "development"),  # dev, staging, prod
})

# =============================================================================
# TRACING SETUP
# =============================================================================
trace_provider = TracerProvider(resource=resource)
trace_exporter = OTLPSpanExporter(insecure=True)
trace_provider.add_span_processor(BatchSpanProcessor(trace_exporter))
trace.set_tracer_provider(trace_provider)
tracer = trace.get_tracer(__name__)

# =============================================================================
# METRICS SETUP
# =============================================================================
metric_reader = PeriodicExportingMetricReader(
    OTLPMetricExporter(insecure=True),
    export_interval_millis=5000  # Export every 5 seconds
)
meter_provider = MeterProvider(resource=resource, metric_readers=[metric_reader])
metrics.set_meter_provider(meter_provider)
meter = metrics.get_meter(__name__)

# Define metrics
# Counters - track cumulative values
request_counter = meter.create_counter(
    name="todo.requests.total",
    description="Total number of requests by endpoint and status",
    unit="1"
)

todo_operations_counter = meter.create_counter(
    name="todo.operations.total",
    description="Total CRUD operations on todos",
    unit="1"
)

error_counter = meter.create_counter(
    name="todo.errors.total",
    description="Total errors by type",
    unit="1"
)

# Histograms - track distributions
request_duration_histogram = meter.create_histogram(
    name="todo.request.duration",
    description="Request duration in milliseconds",
    unit="ms"
)

# UpDownCounters - track values that go up and down
active_todos_counter = meter.create_up_down_counter(
    name="todo.active.count",
    description="Current number of active (incomplete) todos",
    unit="1"
)

# Gauges via callback - for point-in-time values
def get_total_todos_callback(options):
    yield metrics.Observation(len(todos), {"type": "total"})
    yield metrics.Observation(
        sum(1 for t in todos.values() if t.get("completed")),
        {"type": "completed"}
    )
    yield metrics.Observation(
        sum(1 for t in todos.values() if not t.get("completed")),
        {"type": "pending"}
    )

meter.create_observable_gauge(
    name="todo.count",
    callbacks=[get_total_todos_callback],
    description="Current todo counts by status",
    unit="1"
)

# =============================================================================
# LOGGING SETUP
# =============================================================================
logger_provider = LoggerProvider(resource=resource)
log_exporter = OTLPLogExporter(insecure=True)
logger_provider.add_log_record_processor(BatchLogRecordProcessor(log_exporter))
set_logger_provider(logger_provider)

handler = LoggingHandler(level=logging.DEBUG, logger_provider=logger_provider)
logging.getLogger().addHandler(handler)
logging.getLogger().setLevel(logging.DEBUG)

LoggingInstrumentor().instrument(set_logging_format=True)
logger = logging.getLogger("flask-todo-api")

# =============================================================================
# FLASK APP
# =============================================================================
app = Flask(__name__)

FlaskInstrumentor().instrument_app(app)
RequestsInstrumentor().instrument()

# In-memory todo storage
todos = {}
todo_counter = 0


class RandomChaos:
    """Simulates random failures for testing observability"""

    @staticmethod
    def maybe_fail(failure_rate=0.2):
        if random.random() < failure_rate:
            error_types = [
                ("ValueError", ValueError("Invalid data encountered")),
                ("RuntimeError", RuntimeError("Unexpected runtime error")),
                ("ConnectionError", ConnectionError("Database connection failed")),
                ("TimeoutError", TimeoutError("Operation timed out")),
            ]
            error_name, error = random.choice(error_types)
            error_counter.add(1, {"error.type": error_name})
            raise error

    @staticmethod
    def maybe_slow(slow_rate=0.3, max_delay=2.0):
        if random.random() < slow_rate:
            delay = random.uniform(0.5, max_delay)
            logger.warning(f"Simulating slow response: {delay:.2f}s delay")
            time.sleep(delay)


@app.before_request
def before_request():
    g.start_time = time.time()


@app.after_request
def after_request(response):
    if hasattr(g, 'start_time'):
        duration_ms = (time.time() - g.start_time) * 1000

        # Record request duration
        request_duration_histogram.record(
            duration_ms,
            {
                "http.method": request.method,
                "http.route": request.path,
                "http.status_code": str(response.status_code),
            }
        )

        # Count requests
        request_counter.add(
            1,
            {
                "http.method": request.method,
                "http.route": request.path,
                "http.status_code": str(response.status_code),
            }
        )
    return response


@app.route('/health', methods=['GET'])
def health():
    logger.debug("Health check requested")
    return jsonify({
        "status": "healthy",
        "cloud": os.getenv("CLOUD_PROVIDER", "unknown"),
        "region": os.getenv("CLOUD_REGION", "unknown"),
        "pod": os.getenv("POD_NAME", "unknown"),
    })


@app.route('/todos', methods=['GET'])
def get_todos():
    with tracer.start_as_current_span("get-all-todos") as span:
        logger.info("Fetching all todos")
        RandomChaos.maybe_slow(slow_rate=0.2)
        RandomChaos.maybe_fail(failure_rate=0.1)

        span.set_attribute("todo.count", len(todos))
        todo_operations_counter.add(1, {"operation": "list"})

        logger.info(f"Returning {len(todos)} todos")
        return jsonify({"todos": list(todos.values())})


@app.route('/todos/<int:todo_id>', methods=['GET'])
def get_todo(todo_id):
    with tracer.start_as_current_span("get-todo") as span:
        span.set_attribute("todo.id", todo_id)
        logger.info(f"Fetching todo with id={todo_id}")

        RandomChaos.maybe_slow(slow_rate=0.25)
        RandomChaos.maybe_fail(failure_rate=0.15)

        todo_operations_counter.add(1, {"operation": "get"})

        if todo_id not in todos:
            span.set_attribute("error", True)
            logger.warning(f"Todo not found: id={todo_id}")
            error_counter.add(1, {"error.type": "NotFound"})
            return jsonify({"error": "Todo not found"}), 404

        logger.debug(f"Found todo: {todos[todo_id]}")
        return jsonify(todos[todo_id])


@app.route('/todos', methods=['POST'])
def create_todo():
    global todo_counter

    with tracer.start_as_current_span("create-todo") as span:
        logger.info("Creating new todo")
        RandomChaos.maybe_slow(slow_rate=0.3)
        RandomChaos.maybe_fail(failure_rate=0.2)

        data = request.get_json()
        if not data or 'title' not in data:
            span.set_attribute("error", True)
            logger.error("Failed to create todo: title is required")
            error_counter.add(1, {"error.type": "ValidationError"})
            return jsonify({"error": "Title is required"}), 400

        todo_counter += 1
        todo = {
            "id": todo_counter,
            "title": data['title'],
            "description": data.get('description', ''),
            "completed": False,
            "priority": data.get('priority', 'medium'),
            "created_at": time.time(),
        }
        todos[todo_counter] = todo

        span.set_attribute("todo.id", todo_counter)
        span.set_attribute("todo.title", data['title'])

        todo_operations_counter.add(1, {"operation": "create"})
        active_todos_counter.add(1)  # New todo is active

        logger.info(f"Created todo: id={todo_counter}, title={data['title']}")
        return jsonify(todo), 201


@app.route('/todos/<int:todo_id>', methods=['PUT'])
def update_todo(todo_id):
    with tracer.start_as_current_span("update-todo") as span:
        span.set_attribute("todo.id", todo_id)
        logger.info(f"Updating todo id={todo_id}")

        RandomChaos.maybe_slow(slow_rate=0.35)
        RandomChaos.maybe_fail(failure_rate=0.25)

        if todo_id not in todos:
            span.set_attribute("error", True)
            logger.warning(f"Cannot update: todo not found id={todo_id}")
            error_counter.add(1, {"error.type": "NotFound"})
            return jsonify({"error": "Todo not found"}), 404

        data = request.get_json()
        todo = todos[todo_id]
        was_completed = todo.get('completed', False)

        if 'title' in data:
            todo['title'] = data['title']
        if 'description' in data:
            todo['description'] = data['description']
        if 'completed' in data:
            todo['completed'] = data['completed']
            # Track active todo count changes
            if data['completed'] and not was_completed:
                active_todos_counter.add(-1)  # Completed = no longer active
            elif not data['completed'] and was_completed:
                active_todos_counter.add(1)   # Uncompleted = now active
        if 'priority' in data:
            todo['priority'] = data['priority']

        todo_operations_counter.add(1, {"operation": "update"})
        logger.info(f"Updated todo id={todo_id}: {todo}")
        return jsonify(todo)


@app.route('/todos/<int:todo_id>', methods=['DELETE'])
def delete_todo(todo_id):
    with tracer.start_as_current_span("delete-todo") as span:
        span.set_attribute("todo.id", todo_id)
        logger.info(f"Deleting todo id={todo_id}")

        RandomChaos.maybe_slow(slow_rate=0.2)
        RandomChaos.maybe_fail(failure_rate=0.3)

        if todo_id not in todos:
            span.set_attribute("error", True)
            logger.warning(f"Cannot delete: todo not found id={todo_id}")
            error_counter.add(1, {"error.type": "NotFound"})
            return jsonify({"error": "Todo not found"}), 404

        todo = todos[todo_id]
        if not todo.get('completed', False):
            active_todos_counter.add(-1)  # Removing an active todo

        del todos[todo_id]
        todo_operations_counter.add(1, {"operation": "delete"})
        logger.info(f"Deleted todo id={todo_id}")
        return jsonify({"message": "Todo deleted"}), 200


@app.route('/chaos/error', methods=['GET'])
def force_error():
    """Endpoint that always errors - for testing"""
    with tracer.start_as_current_span("forced-error") as span:
        span.set_attribute("chaos.type", "forced_error")
        logger.error("Forced error triggered!")
        error_counter.add(1, {"error.type": "ForcedError"})
        raise Exception("This is a forced error for testing!")


@app.route('/chaos/slow', methods=['GET'])
def force_slow():
    """Endpoint that's always slow - for testing"""
    with tracer.start_as_current_span("forced-slow") as span:
        delay = random.uniform(3, 5)
        span.set_attribute("chaos.type", "forced_slow")
        span.set_attribute("chaos.delay", delay)
        logger.warning(f"Forced slow response: waiting {delay:.2f}s")
        time.sleep(delay)
        logger.info(f"Slow response completed after {delay:.2f}s")
        return jsonify({"message": f"Responded after {delay:.2f}s delay"})


@app.route('/metrics/custom', methods=['GET'])
def custom_metrics_endpoint():
    """Endpoint to view current metrics state"""
    return jsonify({
        "total_todos": len(todos),
        "completed_todos": sum(1 for t in todos.values() if t.get("completed")),
        "active_todos": sum(1 for t in todos.values() if not t.get("completed")),
        "cloud": os.getenv("CLOUD_PROVIDER", "unknown"),
        "region": os.getenv("CLOUD_REGION", "unknown"),
    })


@app.errorhandler(Exception)
def handle_exception(e):
    """Global error handler"""
    current_span = trace.get_current_span()
    current_span.set_attribute("error", True)
    current_span.set_attribute("error.message", str(e))
    current_span.record_exception(e)

    logger.exception(f"Unhandled exception: {type(e).__name__}: {e}")

    return jsonify({
        "error": type(e).__name__,
        "message": str(e)
    }), 500


if __name__ == '__main__':
    logger.info(f"Starting Flask Todo API - Cloud: {os.getenv('CLOUD_PROVIDER', 'unknown')}, Region: {os.getenv('CLOUD_REGION', 'unknown')}")
    app.run(host='0.0.0.0', port=5000)
