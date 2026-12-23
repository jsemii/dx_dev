package com.wificare.voice.care;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import java.time.Instant;
import java.util.Optional;
import java.util.UUID;

import com.wificare.voice.alarm.delivery.AlarmDeliveryProperties;
import com.wificare.voice.alarm.delivery.AlarmPlaybackException;
import com.wificare.voice.alarm.delivery.AlarmPlaybackPort;
import com.wificare.voice.alarm.delivery.AlarmPlaybackResult;
import com.wificare.voice.dto.RegisteredVoice;
import com.wificare.voice.service.ElevenLabsTextToSpeechService;
import com.wificare.voice.service.VoiceProfileRepository;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

class CareGuidancePlaybackServiceTests {
    private static final UUID CARE_ID = UUID.fromString("11111111-1111-4111-8111-111111111111");
    private static final UUID REQUEST_ID = UUID.fromString("22222222-2222-4222-8222-222222222222");
    private static final Instant STARTED = Instant.parse("2026-09-30T00:00:00Z");

    private final VoiceProfileRepository voices = mock(VoiceProfileRepository.class);
    private final ElevenLabsTextToSpeechService textToSpeech = mock(ElevenLabsTextToSpeechService.class);
    private final AlarmPlaybackPort playback = mock(AlarmPlaybackPort.class);
    private final AlarmDeliveryProperties properties = new AlarmDeliveryProperties(
            false, 120_000, 1_024, "http://127.0.0.1:3001",
            "12345678901234567890123456789012", 150_000, 90);
    private final CareGuidancePlaybackService service = new CareGuidancePlaybackService(
            voices, textToSpeech, playback, properties);

    @BeforeEach
    void availablePlayer() {
        when(playback.unavailableReason("home_23")).thenReturn(null);
    }

    @Test
    void sensorMealUsesLatestAvailableVoiceAndOnlyTheAllowlistedSensorPhrase() {
        when(voices.findLatestVerified("home_23")).thenReturn(Optional.of(
                new RegisteredVoice("provider-voice", "가족 목소리", false, STARTED)));
        when(textToSpeech.generateSpeech("provider-voice", CarePhraseCatalog.SENSOR_MEAL_GUIDANCE))
                .thenReturn(new byte[] {1, 2, 3});
        when(playback.play(eq("home_23"), eq(CARE_ID), eq(REQUEST_ID), any(), eq("audio/mpeg")))
                .thenReturn(new AlarmPlaybackResult(
                        REQUEST_ID, "COMPLETED", STARTED, STARTED.plusSeconds(1), null));

        var result = service.deliver("home_23", CARE_ID, REQUEST_ID, "MEAL",
                CarePhraseCatalog.SENSOR_MEAL_GUIDANCE);

        assertThat(result.startedAt()).isEqualTo(STARTED);
        verify(textToSpeech).generateSpeech("provider-voice", CarePhraseCatalog.SENSOR_MEAL_GUIDANCE);
    }

    @Test
    void noVoiceOrUnavailablePlayerNeverCallsTtsOrPlayback() {
        when(voices.findLatestVerified("home_23")).thenReturn(Optional.empty());
        assertThatThrownBy(() -> service.deliver("home_23", CARE_ID, REQUEST_ID, "MEAL",
                CarePhraseCatalog.SENSOR_MEAL_GUIDANCE))
                .isInstanceOfSatisfying(CareGuidanceException.class,
                        error -> assertThat(error.code()).isEqualTo("VOICE_PROFILE_NOT_FOUND"));
        verify(textToSpeech, never()).generateSpeech(any(), any());
        verify(playback, never()).play(any(), any(), any(), any(), any());
    }

    @Test
    void playerBusyIsReportedBeforeTts() {
        when(playback.unavailableReason("home_23")).thenReturn("PLAYER_BUSY");

        assertThatThrownBy(() -> service.deliver("home_23", CARE_ID, REQUEST_ID, "MEAL",
                CarePhraseCatalog.SENSOR_MEAL_GUIDANCE))
                .isInstanceOfSatisfying(CareGuidanceException.class,
                        error -> assertThat(error.code()).isEqualTo("PLAYER_BUSY"));
        verify(voices, never()).findLatestVerified(any());
        verify(textToSpeech, never()).generateSpeech(any(), any());
    }

    @Test
    void missingPlayingAckFailsTheGuidance() {
        when(voices.findLatestVerified("home_23")).thenReturn(Optional.of(
                new RegisteredVoice("provider-voice", "가족 목소리", false, STARTED)));
        when(textToSpeech.generateSpeech(any(), any())).thenReturn(new byte[] {1});
        when(playback.play(any(), any(), any(), any(), any()))
                .thenThrow(new AlarmPlaybackException("PLAYBACK_ACK_TIMEOUT", false));

        assertThatThrownBy(() -> service.deliver("home_23", CARE_ID, REQUEST_ID, "MEAL",
                CarePhraseCatalog.SENSOR_MEAL_GUIDANCE))
                .isInstanceOfSatisfying(CareGuidanceException.class,
                        error -> assertThat(error.code()).isEqualTo("PLAYBACK_ACK_TIMEOUT"));
    }

    @Test
    void malformedCompletionCannotBecomeAPlaybackConfirmation() {
        when(voices.findLatestVerified("home_23")).thenReturn(Optional.of(
                new RegisteredVoice("provider-voice", "가족 목소리", false, STARTED)));
        when(textToSpeech.generateSpeech(any(), any())).thenReturn(new byte[] {1});
        when(playback.play(any(), any(), any(), any(), any()))
                .thenReturn(new AlarmPlaybackResult(
                        UUID.randomUUID(), "COMPLETED", STARTED, null, null));

        assertThatThrownBy(() -> service.deliver("home_23", CARE_ID, REQUEST_ID, "MEAL",
                CarePhraseCatalog.SENSOR_MEAL_GUIDANCE))
                .isInstanceOfSatisfying(CareGuidanceException.class,
                        error -> assertThat(error.code()).isEqualTo("PLAYBACK_FAILED"));
    }

    @Test
    void clientCannotSupplyArbitraryOrMissingSpeechText() {
        assertThatThrownBy(() -> service.deliver("home_23", CARE_ID, REQUEST_ID, null,
                CarePhraseCatalog.SENSOR_MEAL_GUIDANCE))
                .isInstanceOfSatisfying(CareGuidanceException.class,
                        error -> assertThat(error.code()).isEqualTo("UNSUPPORTED_GUIDANCE_TEXT"));
        assertThatThrownBy(() -> service.deliver("home_23", CARE_ID, REQUEST_ID, "MEAL", null))
                .isInstanceOfSatisfying(CareGuidanceException.class,
                        error -> assertThat(error.code()).isEqualTo("UNSUPPORTED_GUIDANCE_TEXT"));
        assertThatThrownBy(() -> service.deliver("home_23", CARE_ID, REQUEST_ID, "MEAL", "임의 문장"))
                .isInstanceOfSatisfying(CareGuidanceException.class,
                        error -> assertThat(error.code()).isEqualTo("UNSUPPORTED_GUIDANCE_TEXT"));
        verify(playback, never()).play(any(), any(), any(), any(), any());
        verify(textToSpeech, never()).generateSpeech(any(), any());
    }

    @Test
    void scheduledMealAndMedicationPhrasesRemainUnchanged() {
        assertThat(CarePhraseCatalog.phraseFor("MEAL")).isEqualTo("엄마~~ 밥 먹어요~~");
        assertThat(CarePhraseCatalog.phraseFor("MEDICATION")).isEqualTo("엄마~~ 약 먹어요~~");
    }
}
