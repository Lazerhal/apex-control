"""Reports each call to Langfuse on this PC (infra/langfuse), and never what was asked or answered.

LiteLLM's own langfuse_otel hides questions and answers, but sends error texts whole, and those can
quote them. It also reports to Langfuse's cloud when it has no address. So this one sends only the
fields listed here, to one fixed address.
"""
import base64
import os

from litellm.integrations.langfuse.langfuse_otel import LangfuseOtelLogger
from litellm.integrations.opentelemetry import OpenTelemetryConfig
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.trace import Status

ADDRESS = "http://langfuse.internal:3000/api/public/otel/v1/traces"
FIELDS = {
    "langfuse.trace.name", "langfuse.generation.name", "langfuse.observation.type",
    "openinference.span.kind", "llm.provider", "llm.model_name", "llm.response.model",
    "llm.token_count.prompt", "llm.token_count.completion", "llm.token_count.total",
    "llm.cost.total", "llm.response.cost", "error.type", "error.code", "http.response.status_code",
}
LONGEST = 100  # characters, of a name


def only_the_fields(span):
    """The span without anything that is not in FIELDS: no events and no error text either."""
    return ReadableSpan(
        name=span.name[:LONGEST], context=span.context, parent=span.parent, resource=span.resource,
        attributes={name: value[:LONGEST] if isinstance(value, str) else value
                    for name, value in span.attributes.items()
                    if name in FIELDS and isinstance(value, (str, int, float))},
        kind=span.kind, instrumentation_scope=span.instrumentation_scope,
        status=Status(span.status.status_code), start_time=span.start_time, end_time=span.end_time)


class OnlyTheFields(SpanExporter):
    def __init__(self, exporter):
        self.exporter = exporter

    def export(self, spans):
        if self.exporter is None:
            return SpanExportResult.SUCCESS
        return self.exporter.export([only_the_fields(span) for span in spans])

    def shutdown(self):
        if self.exporter is not None:
            self.exporter.shutdown()


def exporter():
    public, secret = (os.environ.get(f"LANGFUSE_{name}_KEY") for name in ("PUBLIC", "SECRET"))
    if not (public and secret):
        print("to_langfuse: no LANGFUSE keys, so calls are not reported")
        return None
    login = base64.b64encode(f"{public}:{secret}".encode()).decode()
    return OTLPSpanExporter(endpoint=ADDRESS, headers={
        "Authorization": f"Basic {login}", "x-langfuse-ingestion-version": "4"})


class ToLangfuse(LangfuseOtelLogger):
    def _get_span_processor(self, *args, **kwargs):  # the one place where LiteLLM picks an address
        return BatchSpanProcessor(OnlyTheFields(exporter()))


logger = ToLangfuse(config=OpenTelemetryConfig(exporter="console"), callback_name="langfuse_otel")
