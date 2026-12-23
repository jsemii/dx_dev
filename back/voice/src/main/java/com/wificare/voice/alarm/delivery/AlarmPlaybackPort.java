package com.wificare.voice.alarm.delivery;

import java.util.UUID;

public interface AlarmPlaybackPort {
    boolean isReady(String homeId);

    default String unavailableReason(String homeId) {
        return isReady(homeId) ? null : "PLAYBACK_NOT_READY";
    }

    AlarmPlaybackResult play(String homeId, UUID alarmId, UUID requestId, byte[] audio, String mimeType);
}
