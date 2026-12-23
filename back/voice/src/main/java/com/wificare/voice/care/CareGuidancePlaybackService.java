package com.wificare.voice.care;

import java.time.Instant;
import java.util.UUID;

import com.wificare.voice.alarm.delivery.AlarmDeliveryProperties;
import com.wificare.voice.alarm.delivery.AlarmPlaybackException;
import com.wificare.voice.alarm.delivery.AlarmPlaybackPort;
import com.wificare.voice.alarm.delivery.AlarmPlaybackResult;
import com.wificare.voice.dto.RegisteredVoice;
import com.wificare.voice.exception.ElevenLabsApiException;
import com.wificare.voice.service.ElevenLabsTextToSpeechService;
import com.wificare.voice.service.VoiceProfileRepository;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.http.HttpStatus;
import org.springframework.stereotype.Service;

@Service
public class CareGuidancePlaybackService {
    private static final Logger log = LoggerFactory.getLogger(CareGuidancePlaybackService.class);
    private static final String AUDIO_MIME_TYPE = "audio/mpeg";

    private final VoiceProfileRepository voices;
    private final ElevenLabsTextToSpeechService textToSpeech;
    private final AlarmPlaybackPort playback;
    private final AlarmDeliveryProperties properties;

    public CareGuidancePlaybackService(VoiceProfileRepository voices,
            ElevenLabsTextToSpeechService textToSpeech, AlarmPlaybackPort playback,
            AlarmDeliveryProperties properties) {
        this.voices = voices;
        this.textToSpeech = textToSpeech;
        this.playback = playback;
        this.properties = properties;
    }

    public PlaybackConfirmation deliver(String homeId, UUID careEventId, UUID requestId,
            String careType, String requestedText) {
        String phrase = CarePhraseCatalog.sensorPhraseFor(careType, requestedText);
        if (phrase == null) throw failure("UNSUPPORTED_GUIDANCE_TEXT", HttpStatus.BAD_REQUEST, careEventId);

        String unavailableReason = playback.unavailableReason(homeId);
        if (unavailableReason != null) {
            throw failure(unavailableReason, HttpStatus.CONFLICT, careEventId);
        }

        RegisteredVoice voice;
        try {
            voice = voices.findLatestVerified(homeId).orElse(null);
        } catch (RuntimeException error) {
            throw failure("VOICE_STORE_FAILED", HttpStatus.SERVICE_UNAVAILABLE, careEventId);
        }
        if (voice == null) {
            throw failure("VOICE_PROFILE_NOT_FOUND", HttpStatus.CONFLICT, careEventId);
        }
        log.info("VOICE_PROFILE_SELECTED profile_id={}, name={}, created_at={}",
                voice.voiceId(), voice.name(), voice.createdAt());

        byte[] audio;
        try {
            audio = textToSpeech.generateSpeech(voice.voiceId(), phrase);
        } catch (ElevenLabsApiException error) {
            String code = error.getUpstreamStatus() == 404
                    ? "VOICE_PROVIDER_NOT_FOUND" : "TTS_FAILED";
            throw failure(code, HttpStatus.BAD_GATEWAY, careEventId);
        } catch (RuntimeException error) {
            throw failure("TTS_FAILED", HttpStatus.BAD_GATEWAY, careEventId);
        }
        if (audio == null || audio.length < 1 || audio.length > properties.maxAudioBytes()) {
            String code = audio != null && audio.length > properties.maxAudioBytes()
                    ? "AUDIO_TOO_LARGE" : "INVALID_AUDIO_DATA";
            throw failure(code, HttpStatus.BAD_GATEWAY, careEventId);
        }

        AlarmPlaybackResult result;
        try {
            result = playback.play(homeId, careEventId, requestId, audio, AUDIO_MIME_TYPE);
        } catch (AlarmPlaybackException error) {
            throw failure(error.code(), HttpStatus.SERVICE_UNAVAILABLE, careEventId);
        } catch (RuntimeException error) {
            throw failure("PLAYBACK_REQUEST_FAILED", HttpStatus.SERVICE_UNAVAILABLE, careEventId);
        }
        if (!requestId.equals(result.requestId()) || result.startedAt() == null
                || result.endedAt() == null || result.endedAt().isBefore(result.startedAt())
                || !"COMPLETED".equals(result.status()) || result.failureCode() != null) {
            throw failure(result.failureCode() == null ? "PLAYBACK_FAILED" : result.failureCode(),
                    HttpStatus.SERVICE_UNAVAILABLE, careEventId);
        }
        log.info("Care guidance playback confirmed: care_event_id={}, request_id={}",
                careEventId, requestId);
        return new PlaybackConfirmation(requestId, result.startedAt(), result.endedAt());
    }

    private CareGuidanceException failure(String code, HttpStatus status, UUID careEventId) {
        log.warn("Care guidance playback failed: care_event_id={}, code={}", careEventId, code);
        return new CareGuidanceException(code, status);
    }

    public record PlaybackConfirmation(UUID requestId, Instant startedAt, Instant endedAt) {
    }
}
