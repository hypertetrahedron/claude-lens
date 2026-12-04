"""A standard-library decoder for OTLP/HTTP protobuf log exports.

Claude Code defaults OTEL_EXPORTER_OTLP_PROTOCOL to http/protobuf from CLI
2.1.323, so the receiver has to read ExportLogsServiceRequest as well as the
JSON encoding. This module turns the protobuf bytes into the same dict shape
the JSON path produces (resourceLogs / scopeLogs / logRecords, with
{"stringValue": ...}-style attribute values), so receiver.handle_record does
not know or care which encoding arrived.

Only the fields the receiver reads are kept; every other field is skipped by
wire type. Malformed input raises ProtoError and nothing else, so a caller can
answer 400 instead of crashing a handler thread.

Field numbers (opentelemetry/proto/{collector/logs,logs,common}/v1):
  ExportLogsServiceRequest  resource_logs=1
  ResourceLogs              resource=1  scope_logs=2
  Resource                  attributes=1
  ScopeLogs                 scope=1  log_records=2
  LogRecord                 time_unix_nano=1 (fixed64)  severity_number=2
                            severity_text=3  body=5  attributes=6
                            observed_time_unix_nano=11 (fixed64)  event_name=12
  KeyValue                  key=1  value=2
  AnyValue                  string=1 bool=2 int=3 double=4 array=5 kvlist=6
                            bytes=7
"""
import base64
import struct

MAX_DEPTH = 16          # AnyValue nesting; real attributes are flat


class ProtoError(ValueError):
    """The bytes are not a well-formed protobuf message of the expected shape."""


def _varint(buf, pos):
    result = shift = 0
    while True:
        if pos >= len(buf):
            raise ProtoError("truncated varint")
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, pos
        shift += 7
        if shift > 63:
            raise ProtoError("varint too long")


def _fields(buf):
    """Yield (field_number, wire_type, value) over one message's bytes.

    value is an int for varint/fixed32/fixed64 (fixed ones as raw unsigned)
    and a bytes slice for length-delimited. Groups (wire types 3 and 4) are
    not used by any message here and are rejected.
    """
    pos, end = 0, len(buf)
    while pos < end:
        tag, pos = _varint(buf, pos)
        field, wire = tag >> 3, tag & 7
        if field == 0:
            raise ProtoError("field number 0")
        if wire == 0:
            val, pos = _varint(buf, pos)
        elif wire == 1:
            if pos + 8 > end:
                raise ProtoError("truncated fixed64")
            val = int.from_bytes(buf[pos:pos + 8], "little")
            pos += 8
        elif wire == 2:
            n, pos = _varint(buf, pos)
            if pos + n > end:
                raise ProtoError("truncated length-delimited field")
            val = buf[pos:pos + n]
            pos += n
        elif wire == 5:
            if pos + 4 > end:
                raise ProtoError("truncated fixed32")
            val = int.from_bytes(buf[pos:pos + 4], "little")
            pos += 4
        else:
            raise ProtoError("unsupported wire type %d" % wire)
        yield field, wire, val


def _text(raw):
    try:
        return bytes(raw).decode("utf-8")
    except UnicodeDecodeError:
        return bytes(raw).decode("utf-8", "replace")


def _signed64(n):
    return n - (1 << 64) if n >= 1 << 63 else n


def any_value(buf, depth=0):
    """AnyValue bytes -> {"stringValue": ...} style dict ({} when unset)."""
    if depth > MAX_DEPTH:
        raise ProtoError("AnyValue nested too deeply")
    out = {}
    for field, wire, val in _fields(buf):
        if field == 1 and wire == 2:
            out = {"stringValue": _text(val)}
        elif field == 2 and wire == 0:
            out = {"boolValue": bool(val)}
        elif field == 3 and wire == 0:
            # The JSON encoding carries int64 as a string; attr_dict int()s it
            # either way, so the two are interchangeable downstream.
            out = {"intValue": str(_signed64(val))}
        elif field == 4 and wire == 1:
            out = {"doubleValue": struct.unpack("<d", val.to_bytes(8, "little"))[0]}
        elif field == 5 and wire == 2:
            out = {"arrayValue": {"values": [
                any_value(v, depth + 1)
                for f, w, v in _fields(val) if f == 1 and w == 2]}}
        elif field == 6 and wire == 2:
            out = {"kvlistValue": {"values": key_values(val, depth + 1)}}
        elif field == 7 and wire == 2:
            out = {"bytesValue": base64.b64encode(bytes(val)).decode("ascii")}
    return out


def key_value(buf, depth=0):
    key, value = "", {}
    for field, wire, val in _fields(buf):
        if field == 1 and wire == 2:
            key = _text(val)
        elif field == 2 and wire == 2:
            value = any_value(val, depth)
    return {"key": key, "value": value}


def key_values(buf, depth=0):
    """A KeyValueList's bytes -> list of KeyValue dicts."""
    return [key_value(v, depth) for f, w, v in _fields(buf) if f == 1 and w == 2]


def _attrs(buf, field_no):
    return [key_value(v) for f, w, v in _fields(buf) if f == field_no and w == 2]


def log_record(buf):
    rec = {"attributes": []}
    for field, wire, val in _fields(buf):
        if field == 1 and wire == 1:
            rec["timeUnixNano"] = str(val)
        elif field == 11 and wire == 1:
            rec["observedTimeUnixNano"] = str(val)
        elif field == 2 and wire == 0:
            rec["severityNumber"] = val
        elif field == 3 and wire == 2:
            rec["severityText"] = _text(val)
        elif field == 5 and wire == 2:
            rec["body"] = any_value(val)
        elif field == 6 and wire == 2:
            rec["attributes"].append(key_value(val))
        elif field == 12 and wire == 2:
            rec["eventName"] = _text(val)
    return rec


def decode_export_logs(buf):
    """ExportLogsServiceRequest bytes -> the OTLP/JSON payload dict."""
    buf = memoryview(bytes(buf))
    resource_logs = []
    for field, wire, val in _fields(buf):
        if not (field == 1 and wire == 2):
            continue
        rl = {"resource": {"attributes": []}, "scopeLogs": []}
        for f2, w2, v2 in _fields(val):
            if f2 == 1 and w2 == 2:
                rl["resource"]["attributes"] = _attrs(v2, 1)
            elif f2 == 2 and w2 == 2:
                sl = {"logRecords": []}
                for f3, w3, v3 in _fields(v2):
                    if f3 == 2 and w3 == 2:
                        sl["logRecords"].append(log_record(v3))
                rl["scopeLogs"].append(sl)
        resource_logs.append(rl)
    return {"resourceLogs": resource_logs}


def validate_metrics(buf):
    """Check an ExportMetricsServiceRequest is well-formed, keeping nothing.

    The receiver ignores metrics content; this only walks the top level so a
    truncated body is still a 400 rather than a silent 200.
    """
    for _ in _fields(memoryview(bytes(buf))):
        pass
