// StatusWebServer.cpp

#include "StatusWebServer.h"

#include "NetworkStatus.h"
#include "StatusPage.h"

#include <math.h>

#ifndef FIRMWARE_VERSION
#define FIRMWARE_VERSION "dev"
#endif

StatusWebServer::StatusWebServer(EventLog &log, const ClockSync &clock, BootInfo &boot,
                                 const DeviceStatus &status, const char *controlToken, bool (*pressDoor)(),
                                 DoorWebCommandPolicy::Result (*commandDoor)(
                                     DoorWebCommandPolicy::Command),
                                 bool (*setControlEnabled)(bool))
    : _log(log), _clock(clock), _boot(boot), _status(status), _controlToken(controlToken), _pressDoor(pressDoor),
      _commandDoor(commandDoor), _setControlEnabled(setControlEnabled) {}

void StatusWebServer::loop() {
  if (!_running) {
    if (!NetworkStatus::hasIp()) return;

    const char *headers[] = {"X-Garage-Control", "X-Garage-Token"};
    _server.collectHeaders(headers, 2);
    _server.on("/", HTTP_GET, [this]() { handleRoot(); });
    _server.on("/api/status", HTTP_GET, [this]() { handleStatus(); });
    _server.on("/api/log", HTTP_GET, [this]() { handleLog(); });
    _server.on("/api/reset-boot-count", HTTP_POST, [this]() { handleResetBootCount(); });
    _server.on("/api/door/press", HTTP_POST, [this]() { handleDoorPress(); });
    _server.on("/api/door/open", HTTP_POST, [this]() {
      handleDoorCommand(DoorWebCommandPolicy::Command::Open, "open");
    });
    _server.on("/api/door/close", HTTP_POST, [this]() {
      handleDoorCommand(DoorWebCommandPolicy::Command::Close, "close");
    });
    _server.on("/api/door/stop", HTTP_POST, [this]() {
      handleDoorCommand(DoorWebCommandPolicy::Command::Stop, "stop");
    });
    _server.on("/api/door/control", HTTP_POST, [this]() { handleControlEnabled(); });
    _server.onNotFound([this]() { handleNotFound(); });
    _server.begin();
    _running = true;
    _log.log("Web UI started: http://%s/", NetworkStatus::ipAddress().c_str());
  }
  _server.handleClient();
}

void StatusWebServer::handleRoot() {
  _server.sendHeader("Cache-Control", "no-store");
  _server.send_P(200, "text/html", kStatusPage);
}

void StatusWebServer::handleStatus() {
  const uint32_t nowMs = millis();
  String json;
  json.reserve(512);

  json += "{\"doorClosed\":";
  json += _status.doorClosed ? "true" : "false";
  json += ",\"doorState\":";
  appendJsonString(json, _status.doorState);
  json += ",\"doorMoving\":";
  json += _status.doorMoving ? "true" : "false";
  json += ",\"flashMoving\":";
  json += _status.flashMoving ? "true" : "false";
  json += ",\"obstruction\":";
  json += _status.obstruction ? "true" : "false";
  json += ",\"controlPending\":";
  json += _status.controlPending ? "true" : "false";
  json += ",\"controlEnabled\":";
  json += _status.controlEnabled ? "true" : "false";
  json += ",\"doorChanges\":";
  json += _status.doorChanges;
  json += ",\"lastChangeAgoS\":";
  json += _status.hasChanged ? String((nowMs - _status.lastChangeMs) / 1000) : String(-1);
  json += ",\"uptimeMs\":";
  json += nowMs;
  json += ",\"epoch\":";
  json += String((uint32_t)_clock.now());
  json += ",\"wifi\":";
  json += NetworkStatus::hasIp() ? "true" : "false";
  json += ",\"ssid\":";
  appendJsonString(json, NetworkStatus::ssid().c_str());
  json += ",\"rssi\":";
  json += NetworkStatus::rssi();
  json += ",\"deviceName\":";
  appendJsonString(json, _status.deviceName);
  json += ",\"ip\":";
  appendJsonString(json, NetworkStatus::ipAddress().c_str());
  json += ",\"bootCount\":";
  json += _boot.bootCount();
  json += ",\"resetReason\":";
  appendJsonString(json, _boot.resetReason());
  json += ",\"freeHeap\":";
  json += ESP.getFreeHeap();
  json += ",\"minFreeHeap\":";
  json += ESP.getMinFreeHeap();
  json += ",\"firmware\":";
  appendJsonString(json, FIRMWARE_VERSION " (" __DATE__ " " __TIME__ ")");
  json += ",\"cpuTemperatureC\":";
  const float temperature = temperatureRead();
  json += isfinite(temperature) ? String(temperature, 1) : String("null");
  json += "}";

  _server.sendHeader("Cache-Control", "no-store");
  _server.send(200, "application/json", json);
}

void StatusWebServer::handleLog() {
  uint32_t since = 0;
  if (_server.hasArg("since")) {
    since = strtoul(_server.arg("since").c_str(), nullptr, 10);
  }

  String json;
  json.reserve(1024);
  json += "{\"latest\":";
  json += _log.latestSeq();
  json += ",\"now\":";
  json += millis();
  json += ",\"epoch\":";
  json += String((uint32_t)_clock.now());
  json += ",\"entries\":[";

  bool first = true;
  _log.forEachSince(since, [&](const EventLog::Entry &e) {
    if (!first) json += ',';
    first = false;
    json += "{\"s\":";
    json += e.seq;
    json += ",\"t\":";
    json += e.uptimeMs;
    json += ",\"m\":";
    appendJsonString(json, e.text);
    json += '}';
  });
  json += "]}";

  _server.sendHeader("Cache-Control", "no-store");
  _server.send(200, "application/json", json);
}

bool StatusWebServer::authorizeControl() {
  if (_controlToken[0] != '\0' && _server.header("X-Garage-Token") == _controlToken)
    return true;
  _server.sendHeader("Cache-Control", "no-store");
  _server.send(401, "text/plain", "Invalid garage control token");
  return false;
}

void StatusWebServer::handleResetBootCount() {
  if (!authorizeControl()) return;
  if (_server.header("X-Garage-Control") != "reset") {
    _server.send(400, "text/plain", "Invalid request");
    return;
  }
  _boot.resetCount();
  _log.log("Boot count reset from web UI");
  _server.sendHeader("Cache-Control", "no-store");
  _server.send(200, "application/json", "{\"ok\":true}");
}

void StatusWebServer::handleDoorPress() {
  if (!authorizeControl()) return;
  _server.sendHeader("Cache-Control", "no-store");
  if (_server.header("X-Garage-Control") != "press" || _server.arg("plain") != "press") {
    _server.send(400, "text/plain", "Invalid request");
  } else if (!_status.controlEnabled) {
    _server.send(403, "text/plain", "Door control is disabled");
  } else if (!_pressDoor()) {
    _server.send(409, "text/plain", "Opener is busy");
  } else {
    _server.send(200, "application/json", "{\"ok\":true}");
  }
}

void StatusWebServer::handleDoorCommand(DoorWebCommandPolicy::Command command,
                                        const char *token) {
  if (!authorizeControl()) return;
  _server.sendHeader("Cache-Control", "no-store");
  if (_server.header("X-Garage-Control") != token || _server.arg("plain") != token) {
    _server.send(400, "text/plain", "Invalid request");
  } else if (!_status.controlEnabled) {
    _server.send(403, "text/plain", "Door control is disabled");
  } else {
    const DoorWebCommandPolicy::Result result = _commandDoor(command);
    if (result.action == DoorWebCommandPolicy::Action::Failed) {
      _server.send(409, "text/plain", "Opener is busy");
    } else if (result.action == DoorWebCommandPolicy::Action::Press) {
      _server.send(200, "application/json", "{\"ok\":true,\"pressed\":true}");
    } else {
      String json = result.action == DoorWebCommandPolicy::Action::NoOp
                        ? "{\"ok\":true,\"pressed\":false,\"reason\":"
                        : "{\"ok\":false,\"pressed\":false,\"reason\":";
      appendJsonString(json, result.reason);
      json += '}';
      _server.send(200, "application/json", json);
    }
  }
}

void StatusWebServer::handleControlEnabled() {
  if (!authorizeControl()) return;
  _server.sendHeader("Cache-Control", "no-store");
  const String value = _server.arg("plain");
  if (_server.header("X-Garage-Control") != "control" ||
      (value != "enable" && value != "disable")) {
    _server.send(400, "text/plain", "Invalid request");
  } else if (!_setControlEnabled(value == "enable")) {
    _server.send(500, "text/plain",
                 "Could not save setting; control is disabled until reboot, but the previous setting may return");
  } else {
    _server.send(200, "application/json", "{\"ok\":true}");
  }
}

void StatusWebServer::handleNotFound() {
  _server.send(404, "text/plain", "Not found");
}

void StatusWebServer::appendJsonString(String &out, const char *s) {
  out += '"';
  for (; *s; ++s) {
    const char c = *s;
    switch (c) {
      case '"':  out += "\\\""; break;
      case '\\': out += "\\\\"; break;
      case '\n': out += "\\n";  break;
      case '\r': out += "\\r";  break;
      case '\t': out += "\\t";  break;
      default:
        if ((uint8_t)c < 0x20) {
          char buf[8];
          snprintf(buf, sizeof(buf), "\\u%04x", c);
          out += buf;
        } else {
          out += c;
        }
    }
  }
  out += '"';
}
