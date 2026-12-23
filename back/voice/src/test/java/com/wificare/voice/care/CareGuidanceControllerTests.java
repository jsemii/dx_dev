package com.wificare.voice.care;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;

import java.time.Instant;
import java.util.Map;
import java.util.UUID;

import com.wificare.voice.alarm.delivery.AlarmDeliveryProperties;
import com.wificare.voice.care.CareGuidanceController.GuidanceRequest;
import com.wificare.voice.care.CareGuidancePlaybackService.PlaybackConfirmation;
import org.junit.jupiter.api.Test;

class CareGuidanceControllerTests {
    private static final String TOKEN = "12345678901234567890123456789012";
    private static final UUID CARE_ID = UUID.fromString("11111111-1111-4111-8111-111111111111");
    private static final UUID REQUEST_ID = UUID.fromString("22222222-2222-4222-8222-222222222222");

    private final CareGuidancePlaybackService service = mock(CareGuidancePlaybackService.class);
    private final AlarmDeliveryProperties properties = new AlarmDeliveryProperties(
            false, 120_000, 1_024, "http://127.0.0.1:3001", TOKEN, 150_000, 90);
    private final CareGuidanceController controller = new CareGuidanceController(service, properties);

    @Test
    void internalTokenAndNoBrowserOriginAreRequired() {
        GuidanceRequest request = request();
        assertThatThrownBy(() -> controller.deliver("wrong", null, request))
                .isInstanceOfSatisfying(CareGuidanceException.class,
                        error -> assertThat(error.code()).isEqualTo("INVALID_INTERNAL_TOKEN"));
        assertThatThrownBy(() -> controller.deliver(TOKEN, "http://127.0.0.1:5175", request))
                .isInstanceOfSatisfying(CareGuidanceException.class,
                        error -> assertThat(error.code()).isEqualTo("INVALID_INTERNAL_TOKEN"));
    }

    @Test
    void confirmedResponseContainsNoAudioVoiceOrToken() {
        Instant started = Instant.parse("2026-09-30T00:00:00Z");
        when(service.deliver("home_23", CARE_ID, REQUEST_ID, "MEAL",
                CarePhraseCatalog.SENSOR_MEAL_GUIDANCE))
                .thenReturn(new PlaybackConfirmation(REQUEST_ID, started, started.plusSeconds(1)));

        var response = controller.deliver(TOKEN, null, request());

        assertThat(response.getStatusCode().value()).isEqualTo(200);
        assertThat(response.getBody()).isEqualTo(Map.of(
                "request_id", REQUEST_ID.toString(),
                "status", "PLAYBACK_CONFIRMED",
                "started_at", started.toString(),
                "ended_at", started.plusSeconds(1).toString()));
        assertThat(response.getBody().toString()).doesNotContain("provider", "audio", TOKEN);
    }

    private static GuidanceRequest request() {
        return new GuidanceRequest(
                "home_23", CARE_ID.toString(), REQUEST_ID.toString(), "MEAL",
                CarePhraseCatalog.SENSOR_MEAL_GUIDANCE);
    }
}
