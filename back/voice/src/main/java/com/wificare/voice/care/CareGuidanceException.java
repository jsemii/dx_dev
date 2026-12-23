package com.wificare.voice.care;

import org.springframework.http.HttpStatus;

public class CareGuidanceException extends RuntimeException {
    private final String code;
    private final HttpStatus status;

    public CareGuidanceException(String code, HttpStatus status) {
        super(code);
        this.code = code;
        this.status = status;
    }

    public String code() {
        return code;
    }

    public HttpStatus status() {
        return status;
    }
}
