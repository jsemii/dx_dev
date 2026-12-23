package com.wificare.voice.care;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.Map;
import java.util.UUID;
import java.util.regex.Pattern;

import com.wificare.voice.alarm.delivery.AlarmDeliveryProperties;
import com.wificare.voice.care.CareGuidancePlaybackService.PlaybackConfirmation;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

@RestController
@RequestMapping("/internal/care")
public class CareGuidanceController {
    private static final Pattern HOME_ID = Pattern.compile("[A-Za-z0-9_-]{1,128}");

    private final CareGuidancePlaybackService service;
    private final AlarmDeliveryProperties properties;

    public CareGuidanceController(CareGuidancePlaybackService service,
            AlarmDeliveryProperties properties) {
        this.service = service;
        this.properties = properties;
    }

    @PostMapping("/guidance")
    public ResponseEntity<?> deliver(
            @RequestHeader(value = "X-Internal-Token", required = false) String token,
            @RequestHeader(value = "Origin", required = false) String origin,
            @RequestBody GuidanceRequest request) {
        if (!properties.hasValidInternalToken()) {
            throw new CareGuidanceException("INTERNAL_AUTH_NOT_CONFIGURED",
                    HttpStatus.SERVICE_UNAVAILABLE);
        }
        if (origin != null || !secureEqual(token, properties.internalToken())) {
            throw new CareGuidanceException("INVALID_INTERNAL_TOKEN", HttpStatus.UNAUTHORIZED);
        }
        if (request == null || request.homeId() == null
                || !HOME_ID.matcher(request.homeId()).matches()) {
            throw new CareGuidanceException("INVALID_HOME_ID", HttpStatus.BAD_REQUEST);
        }
        UUID careEventId = parseUuid(request.careEventId(), "INVALID_CARE_EVENT_ID");
        UUID requestId = parseUuid(request.requestId(), "INVALID_REQUEST_ID");
        PlaybackConfirmation confirmation = service.deliver(
                request.homeId(), careEventId, requestId, request.careType(), request.text());
        return ResponseEntity.ok(Map.of(
                "request_id", confirmation.requestId().toString(),
                "status", "PLAYBACK_CONFIRMED",
                "started_at", confirmation.startedAt().toString(),
                "ended_at", confirmation.endedAt().toString()));
    }

    @ExceptionHandler(CareGuidanceException.class)
    public ResponseEntity<?> careFailure(CareGuidanceException error) {
        return ResponseEntity.status(error.status()).body(Map.of(
                "error", Map.of("code", error.code())));
    }

    private static UUID parseUuid(String value, String code) {
        try {
            return UUID.fromString(value);
        } catch (IllegalArgumentException | NullPointerException error) {
            throw new CareGuidanceException(code, HttpStatus.BAD_REQUEST);
        }
    }

    private static boolean secureEqual(String supplied, String expected) {
        byte[] left = supplied == null ? new byte[0] : supplied.getBytes(StandardCharsets.UTF_8);
        byte[] right = expected.getBytes(StandardCharsets.UTF_8);
        return MessageDigest.isEqual(left, right);
    }

    public record GuidanceRequest(
            @com.fasterxml.jackson.annotation.JsonProperty("home_id") String homeId,
            @com.fasterxml.jackson.annotation.JsonProperty("care_event_id") String careEventId,
            @com.fasterxml.jackson.annotation.JsonProperty("request_id") String requestId,
            @com.fasterxml.jackson.annotation.JsonProperty("care_type") String careType,
            @com.fasterxml.jackson.annotation.JsonProperty("text") String text) {
    }
}
