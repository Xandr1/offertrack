package com.offertrack.auth;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.verifyNoInteractions;
import static org.mockito.Mockito.when;

import com.nimbusds.jose.JWSAlgorithm;
import com.nimbusds.jose.JWSHeader;
import com.nimbusds.jose.crypto.MACSigner;
import com.nimbusds.jwt.JWTClaimsSet;
import com.nimbusds.jwt.SignedJWT;
import com.offertrack.auth.dto.AuthResponse;
import com.offertrack.config.SecurityConfig;
import java.time.Duration;
import java.time.Instant;
import java.util.Date;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.mockito.Mock;
import org.mockito.junit.jupiter.MockitoExtension;
import org.springframework.boot.test.system.CapturedOutput;
import org.springframework.boot.test.system.OutputCaptureExtension;
import org.springframework.http.HttpHeaders;
import org.springframework.mock.web.MockHttpServletRequest;
import org.springframework.mock.web.MockHttpServletResponse;
import org.springframework.security.authentication.TestingAuthenticationToken;
import org.springframework.security.core.Authentication;
import org.springframework.security.core.authority.SimpleGrantedAuthority;
import org.springframework.security.oauth2.client.authentication.OAuth2AuthenticationToken;
import org.springframework.security.oauth2.client.oidc.authentication.OidcIdTokenDecoderFactory;
import org.springframework.security.oauth2.client.registration.ClientRegistration;
import org.springframework.security.oauth2.core.AuthorizationGrantType;
import org.springframework.security.oauth2.core.oidc.OidcIdToken;
import org.springframework.security.oauth2.core.oidc.OidcUserInfo;
import org.springframework.security.oauth2.core.oidc.user.DefaultOidcUser;
import org.springframework.security.oauth2.core.oidc.user.OidcUser;
import org.springframework.security.oauth2.core.user.DefaultOAuth2User;
import org.springframework.security.oauth2.jose.jws.MacAlgorithm;
import org.springframework.security.web.csrf.CookieCsrfTokenRepository;

@ExtendWith({MockitoExtension.class, OutputCaptureExtension.class})
class GoogleOAuth2SuccessHandlerTest {
  private static final UUID USER_ID = UUID.fromString("11111111-1111-1111-1111-111111111111");

  @Mock private AuthService authService;
  @Mock private AuthSessionCleanup cleanup;
  @Mock private AuthTokenCleanup tokenCleanup;
  private final CookieOAuth2AuthorizationRequestRepository authorizationRequestRepository =
      new CookieOAuth2AuthorizationRequestRepository("test-oauth-cookie-secret");
  private GoogleOAuth2SuccessHandler handler;

  @BeforeEach
  void setUp() {
    JwtProperties jwtProperties = new JwtProperties();
    jwtProperties.setAccessTokenTtl(Duration.ofHours(48));
    CookieCsrfTokenRepository csrfTokenRepository = new CookieCsrfTokenRepository();
    csrfTokenRepository.setCookieName("XSRF-TOKEN");
    csrfTokenRepository.setCookiePath("/");
    csrfTokenRepository.setCookieCustomizer(cookie -> cookie.httpOnly(true));
    handler =
        new GoogleOAuth2SuccessHandler(
            authService,
            new CookieService(new AuthCookieProperties(), java.time.Clock.systemUTC()),
            new CsrfTokenInvalidationService(csrfTokenRepository),
            authorizationRequestRepository,
            "http://localhost:3000/",
            cleanup,
            tokenCleanup);
  }

  @Test
  void validOidcUserSetsAccessTokenClearsOAuthCookieAndRedirectsToDashboard() throws Exception {
    MockHttpServletResponse response = new MockHttpServletResponse();
    when(authService.loginWithGoogle(
            new GoogleIdentity("google-subject", "user@gmail.com", "Google User", true, null)))
        .thenReturn(
            new AuthService.AuthResult(
                new SessionTokens(
                    "jwt-token",
                    "refresh-token",
                    Instant.now().plusSeconds(900),
                    Instant.now().plusSeconds(604800)),
                new AuthResponse(
                    new AuthResponse.UserSummary(USER_ID, "user@gmail.com", "Google User"))));

    handler.onAuthenticationSuccess(
        new MockHttpServletRequest(),
        response,
        googleAuthentication(oidcUser("user@gmail.com", true)));

    assertThat(response.getRedirectedUrl()).isEqualTo("http://localhost:3000/dashboard");
    assertThat(hasAccessTokenCookie(response)).isTrue();
    assertThat(hasClearingOAuthCookie(response)).isTrue();
    assertThat(hasClearingCsrfCookie(response)).isTrue();
    verify(authService)
        .loginWithGoogle(
            new GoogleIdentity("google-subject", "user@gmail.com", "Google User", true, null));
  }

  @Test
  void ownershipClaimsComeOnlyFromIdTokenEvenWithConflictingUserInfo() throws Exception {
    var idClaims =
        Map.<String, Object>of(
            "sub", "google-subject", "email", "third-party@example.com", "email_verified", true);
    var userInfo =
        new OidcUserInfo(
            Map.of(
                "sub",
                "google-subject",
                "email",
                "user@gmail.com",
                "email_verified",
                true,
                "hd",
                "example.com"));
    var principal =
        new DefaultOidcUser(
            List.of(new SimpleGrantedAuthority("ROLE_USER")),
            new OidcIdToken("id-token", Instant.now(), Instant.now().plusSeconds(60), idClaims),
            userInfo);
    var identity =
        new GoogleIdentity("google-subject", "third-party@example.com", null, true, null);
    when(authService.loginWithGoogle(identity)).thenThrow(new AuthenticationRequiredException());
    expectFailure(googleAuthentication(principal), true);
    verify(authService).loginWithGoogle(identity);
  }

  @Test
  void malformedTypedClaimsCannotAuthorizeFirstLink() throws Exception {
    var claims =
        Map.<String, Object>of(
            "sub",
            "google-subject",
            "email",
            "user@gmail.com",
            "email_verified",
            "true",
            "hd",
            List.of("example.com"));
    var principal =
        new DefaultOidcUser(
            List.of(new SimpleGrantedAuthority("ROLE_USER")),
            new OidcIdToken("id-token", Instant.now(), Instant.now().plusSeconds(60), claims));
    var identity =
        new GoogleIdentity("google-subject", "user@gmail.com", null, false, List.of("example.com"));
    when(authService.loginWithGoogle(identity)).thenThrow(new AuthenticationRequiredException());
    expectFailure(googleAuthentication(principal), true);
    verify(authService).loginWithGoogle(identity);
  }

  @Test
  void decoderKeepsGoogleOwnershipClaimTypesWhileValidatingToken() throws Exception {
    // Use a signed, local token to exercise the production claim conversion without network I/O.
    String secret = "local-synthetic-signing-key-at-least-32-bytes";
    var registration =
        ClientRegistration.withRegistrationId("google")
            .clientId("synthetic-client")
            .clientSecret(secret)
            .authorizationGrantType(AuthorizationGrantType.AUTHORIZATION_CODE)
            .redirectUri("https://example.test/callback")
            .authorizationUri("https://example.test/authorize")
            .tokenUri("https://example.test/token")
            .issuerUri("https://example.test")
            .scope("openid")
            .build();
    var factory =
        (OidcIdTokenDecoderFactory) new SecurityConfig(null, null, null).idTokenDecoderFactory();
    factory.setJwsAlgorithmResolver(ignored -> MacAlgorithm.HS256);
    var now = Instant.now();
    var signed =
        new SignedJWT(
            new JWSHeader(JWSAlgorithm.HS256),
            new JWTClaimsSet.Builder()
                .issuer("https://example.test")
                .subject("google-subject")
                .audience("synthetic-client")
                .issueTime(Date.from(now))
                .expirationTime(Date.from(now.plusSeconds(60)))
                .claim("email", "user@gmail.com")
                .claim("email_verified", "true")
                .claim("hd", List.of("example.com"))
                .build());
    signed.sign(new MACSigner(secret));
    var decoded = factory.createDecoder(registration).decode(signed.serialize());
    assertThat(decoded.getClaims().get("email_verified") instanceof String).isTrue();
    assertThat(decoded.getClaims().get("hd") instanceof List<?>).isTrue();
    var principal =
        new DefaultOidcUser(
            List.of(new SimpleGrantedAuthority("ROLE_USER")),
            new OidcIdToken(
                decoded.getTokenValue(),
                decoded.getIssuedAt(),
                decoded.getExpiresAt(),
                decoded.getClaims()));
    var identity =
        new GoogleIdentity("google-subject", "user@gmail.com", null, false, List.of("example.com"));
    when(authService.loginWithGoogle(identity)).thenThrow(new AuthenticationRequiredException());
    expectFailure(googleAuthentication(principal), true);
    verify(authService).loginWithGoogle(identity);
  }

  @Test
  void wrongRegistrationIdFailsWithoutSettingAccessToken() throws Exception {
    expectFailure(oauth2Authentication("github", oidcUser("user@gmail.com", true)), false);
  }

  @Test
  void nonOidcPrincipalFailsWithoutSettingAccessToken() throws Exception {
    expectFailure(new TestingAuthenticationToken("user@gmail.com", "credentials"), false);
  }

  @Test
  void nonOidcOAuthPrincipalFailsWithoutSettingAccessToken() throws Exception {
    DefaultOAuth2User principal =
        new DefaultOAuth2User(
            List.of(new SimpleGrantedAuthority("ROLE_USER")),
            Map.of("sub", "google-subject"),
            "sub");

    expectFailure(
        new OAuth2AuthenticationToken(principal, principal.getAuthorities(), "google"), false);
  }

  @Test
  void serviceFailureLogsOnlySafeOAuthFields(CapturedOutput output) throws Exception {
    when(authService.loginWithGoogle(org.mockito.ArgumentMatchers.any(GoogleIdentity.class)))
        .thenThrow(
            new IllegalStateException(
                "provider-message-marker oauth-code-marker oauth-token-marker oauth-state-marker"));

    expectFailure(googleAuthentication(oidcUser("user@gmail.com", true)), true);

    assertThat(output.getOut())
        .contains(
            "oauth_login_failed operation=google_oauth_login error_type=IllegalStateException")
        .doesNotContain(
            "provider-message-marker",
            "oauth-code-marker",
            "oauth-token-marker",
            "oauth-state-marker");
  }

  private void expectFailure(Authentication authentication, boolean authServiceExpected)
      throws Exception {
    MockHttpServletResponse response = new MockHttpServletResponse();

    handler.onAuthenticationSuccess(new MockHttpServletRequest(), response, authentication);

    assertThat(response.getRedirectedUrl())
        .isEqualTo("http://localhost:3000/login?oauthError=google");
    assertThat(hasAccessTokenCookie(response)).isFalse();
    assertThat(response.getHeaders(HttpHeaders.SET_COOKIE))
        .noneMatch(header -> header.startsWith(CookieService.REFRESH_TOKEN_COOKIE_NAME + "="));
    assertThat(hasClearingOAuthCookie(response)).isTrue();

    if (!authServiceExpected) {
      verifyNoInteractions(authService);
    }
  }

  private static Authentication googleAuthentication(OidcUser oidcUser) {
    return oauth2Authentication("google", oidcUser);
  }

  private static Authentication oauth2Authentication(String registrationId, OidcUser oidcUser) {
    return new OAuth2AuthenticationToken(
        oidcUser, List.copyOf(oidcUser.getAuthorities()), registrationId);
  }

  private static OidcUser oidcUser(String email, Boolean emailVerified) {
    Map<String, Object> claims = new HashMap<>();
    claims.put("sub", "google-subject");
    claims.put("name", "Google User");

    if (email != null) {
      claims.put("email", email);
    }

    if (emailVerified != null) {
      claims.put("email_verified", emailVerified);
    }

    OidcIdToken idToken =
        new OidcIdToken(
            "id-token", Instant.now(), Instant.now().plusSeconds(60), Map.copyOf(claims));

    return new DefaultOidcUser(List.of(new SimpleGrantedAuthority("ROLE_USER")), idToken);
  }

  private static boolean hasAccessTokenCookie(MockHttpServletResponse response) {
    return response.getHeaders(HttpHeaders.SET_COOKIE).stream()
        .anyMatch(header -> header.contains(CookieService.ACCESS_TOKEN_COOKIE_NAME + "=jwt-token"));
  }

  private static boolean hasClearingOAuthCookie(MockHttpServletResponse response) {
    String cookieName =
        CookieOAuth2AuthorizationRequestRepository.AUTHORIZATION_REQUEST_COOKIE_NAME;

    return response.getHeaders(HttpHeaders.SET_COOKIE).stream()
        .anyMatch(
            header ->
                header.contains(cookieName + "=")
                    && header.contains("Max-Age=0")
                    && header.contains("Path=/")
                    && header.contains("HttpOnly")
                    && header.contains("SameSite=Lax")
                    && header.contains("Secure"));
  }

  private static boolean hasClearingCsrfCookie(MockHttpServletResponse response) {
    return response.getHeaders(HttpHeaders.SET_COOKIE).stream()
        .anyMatch(
            header ->
                header.contains("XSRF-TOKEN=")
                    && header.contains("Max-Age=0")
                    && header.contains("Path=/")
                    && header.contains("HttpOnly"));
  }
}
