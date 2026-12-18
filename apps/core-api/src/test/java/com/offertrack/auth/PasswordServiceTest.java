package com.offertrack.auth;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.AdditionalAnswers.delegatesTo;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.*;

import java.util.List;
import org.junit.jupiter.api.Test;
import org.mockito.ArgumentCaptor;
import org.springframework.security.crypto.bcrypt.BCryptPasswordEncoder;
import org.springframework.security.crypto.password.PasswordEncoder;

class PasswordServiceTest {
  @Test
  void comparesOncePerAttemptAndReusesSameCostDummyHash() {
    var encoder = mock(PasswordEncoder.class, delegatesTo(new BCryptPasswordEncoder()));
    var service = new PasswordService(encoder);
    var dummyPassword = ArgumentCaptor.forClass(String.class);
    verify(encoder).encode(dummyPassword.capture());
    verifyNoMoreInteractions(encoder);

    String realPassword = "synthetic local password";
    String realHash = service.hash(realPassword);
    verify(encoder).encode(realPassword);
    verifyNoMoreInteractions(encoder);
    clearInvocations(encoder);
    String wrongPassword = "synthetic incorrect password";

    assertThat(service.matches(wrongPassword, null)).isFalse();
    assertThat(service.matches(dummyPassword.getValue(), null)).isFalse();
    assertThat(service.matches(realPassword, realHash)).isTrue();
    assertThat(service.matches(wrongPassword, realHash)).isFalse();

    var candidates = ArgumentCaptor.forClass(String.class);
    var hashes = ArgumentCaptor.forClass(String.class);
    verify(encoder, times(4)).matches(candidates.capture(), hashes.capture());
    verify(encoder, never()).encode(anyString());
    verifyNoMoreInteractions(encoder);

    String dummyHash = hashes.getAllValues().getFirst();
    assertThat(
            candidates
                .getAllValues()
                .equals(
                    List.of(wrongPassword, dummyPassword.getValue(), realPassword, wrongPassword)))
        .isTrue();
    assertThat(hashes.getAllValues().equals(List.of(dummyHash, dummyHash, realHash, realHash)))
        .isTrue();
    // Independently establish that the refused dummy match was a real BCrypt match.
    assertThat(new BCryptPasswordEncoder().matches(dummyPassword.getValue(), dummyHash)).isTrue();
    assertThat(dummyHash.substring(4, 6).equals(realHash.substring(4, 6))).isTrue();
  }
}
