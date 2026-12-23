package com.wificare.voice.care;

import java.util.Map;

public final class CarePhraseCatalog {
    public static final String SENSOR_MEAL_GUIDANCE = "엄마~~ 반찬꺼내먹어~~";

    private static final Map<String, String> PHRASES = Map.of(
            "MEAL", "엄마~~ 밥 먹어요~~",
            "MEDICATION", "엄마~~ 약 먹어요~~");

    private CarePhraseCatalog() {
    }

    public static String phraseFor(String careType) {
        return careType == null ? null : PHRASES.get(careType);
    }

    public static String sensorPhraseFor(String careType, String requestedText) {
        return "MEAL".equals(careType) && SENSOR_MEAL_GUIDANCE.equals(requestedText)
                ? SENSOR_MEAL_GUIDANCE : null;
    }
}
