package com.offertrack;

import static com.offertrack.jooq.generated.tables.AuthMailOutbox.AUTH_MAIL_OUTBOX;
import static com.offertrack.jooq.generated.tables.AuthSessions.AUTH_SESSIONS;
import static com.offertrack.jooq.generated.tables.PendingRegistrations.PENDING_REGISTRATIONS;
import static com.offertrack.jooq.generated.tables.UserAuthTokens.USER_AUTH_TOKENS;
import static com.offertrack.jooq.generated.tables.Users.USERS;
import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.hamcrest.Matchers.hasItem;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.doThrow;
import static org.mockito.Mockito.reset;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.verifyNoInteractions;
import static org.springframework.security.test.web.servlet.request.SecurityMockMvcRequestPostProcessors.csrf;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.content;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.cookie;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.header;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.redirectedUrl;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.offertrack.auth.AuthMailDispatcher;
import com.offertrack.auth.AuthService;
import com.offertrack.auth.AuthTokenPurpose;
import com.offertrack.auth.AuthTokenService;
import com.offertrack.auth.CookieService;
import com.offertrack.auth.GoogleIdentity;
import com.offertrack.auth.PasswordService;
import com.offertrack.ratelimit.RateLimitExceededException;
import com.offertrack.ratelimit.RateLimitGuard;
import com.offertrack.ratelimit.RateLimitServiceUnavailableException;
import com.offertrack.users.User;
import com.offertrack.users.UserRepository;
import jakarta.servlet.http.Cookie;
import java.net.URLDecoder;
import java.nio.charset.StandardCharsets;
import java.time.OffsetDateTime;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.regex.Pattern;
import java.util.stream.IntStream;
import org.jooq.DSLContext;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.mockito.ArgumentCaptor;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.boot.webmvc.test.autoconfigure.MockMvcPrint;
import org.springframework.context.annotation.Import;
import org.springframework.http.HttpHeaders;
import org.springframework.http.MediaType;
import org.springframework.mail.MailSendException;
import org.springframework.mail.SimpleMailMessage;
import org.springframework.mail.javamail.JavaMailSender;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.test.context.bean.override.mockito.MockitoSpyBean;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.request.MockHttpServletRequestBuilder;
import tools.jackson.databind.json.JsonMapper;

@SpringBootTest(
    properties = {
      "management.health.mail.enabled=false",
      "GOOGLE_REDIRECT_URI=https://api.staging.myoffertrack.com/login/oauth2/code/google"
    })
@AutoConfigureMockMvc(print = MockMvcPrint.NONE)
@Import(TestcontainersConfiguration.class)
class AuthFlowIntegrationTest {
  private static final String PASSWORD = "initial synthetic passphrase 1";
  private static final String NEW_PASSWORD = "new synthetic passphrase 2";
  private static final Pattern EMAIL_TOKEN_PATTERN = Pattern.compile("token=([A-Za-z0-9_-]+)");

  @Autowired private MockMvc mockMvc;
  @Autowired private JsonMapper mapper;
  @Autowired private UserRepository userRepository;
  @MockitoSpyBean private PasswordService passwordService;
  @Autowired private AuthTokenService authTokenService;
  @Autowired private AuthService authService;
  @Autowired private AuthMailDispatcher dispatcher;
  @Autowired private DSLContext dsl;

  @MockitoBean private JavaMailSender mailSender;
  @MockitoBean private RateLimitGuard rateLimitGuard;

  @BeforeEach
  void cleanDatabase() {
    reset(mailSender, rateLimitGuard);
    dsl.execute("delete from rate_limit_counters");
    dsl.execute("delete from auth_mail_outbox");
    dsl.execute("delete from user_auth_tokens");
    dsl.execute("delete from user_settings");
    dsl.execute("delete from application_interviews");
    dsl.execute("delete from job_applications");
    dsl.execute("delete from users");
  }

  @Test
  void googleOAuthStartRedirectsUnauthenticatedRequests() throws Exception {
    mockMvc
        .perform(get("/auth/oauth2/google/start"))
        .andExpect(status().is3xxRedirection())
        .andExpect(redirectedUrl("/oauth2/authorization/google"));
  }

  @Test
  void googleAuthorizationUsesConfiguredCoreCallbackInsteadOfRequestHost() throws Exception {
    String location =
        mockMvc
            .perform(get("/oauth2/authorization/google"))
            .andExpect(status().is3xxRedirection())
            .andReturn()
            .getResponse()
            .getRedirectedUrl();

    // Keep the full authorization URL, client ID and state out of assertion failures.
    assertThat(
            location != null
                && location.startsWith("https://accounts.google.com/o/oauth2/v2/auth?"))
        .isTrue();
    var callbacks =
        Pattern.compile("[?&]redirect_uri=([^&]*)")
            .matcher(location)
            .results()
            .map(match -> URLDecoder.decode(match.group(1), StandardCharsets.UTF_8))
            .toList();
    assertThat(callbacks)
        .containsExactly("https://api.staging.myoffertrack.com/login/oauth2/code/google");
  }

  @Test
  void registerCreatesUnverifiedUserTokenAndSendsEmailWithoutAuthCookie() throws Exception {
    String email = "register@example.com";

    mockMvc
        .perform(
            registrationRequest(
                """
                {"email":"REGISTER@example.com","password":"Synthetic 8"}
                """))
        .andExpect(status().isOk())
        .andExpect(content().string("{\"emailVerificationRequired\":true}"))
        .andExpect(cookie().doesNotExist(CookieService.ACCESS_TOKEN_COOKIE_NAME))
        .andExpect(cookie().doesNotExist(CookieService.REFRESH_TOKEN_COOKIE_NAME))
        .andExpect(cookie().httpOnly("registration", true))
        .andExpect(cookie().maxAge("registration", 1800));

    User user = userRepository.findByEmail(email).orElseThrow();
    assertThat(user.emailVerifiedAt()).isNull();
    assertThat(user.passwordHash()).isNull();
    assertThat(user.name()).isNull();
    assertThat(dsl.fetchCount(AUTH_SESSIONS, AUTH_SESSIONS.USER_ID.eq(user.id()))).isZero();

    assertThat(countUnconsumedTokens(user.id())).isZero();
    verifyNoInteractions(mailSender);
    assertThat(dispatcher.dispatchOne()).isTrue();

    assertThat(
            dsl.fetchCount(
                USER_AUTH_TOKENS,
                USER_AUTH_TOKENS.USER_ID.eq(user.id()),
                USER_AUTH_TOKENS.PURPOSE.eq(AuthTokenPurpose.EMAIL_VERIFICATION.value())))
        .isEqualTo(1);

    String tokenHash =
        dsl.select(USER_AUTH_TOKENS.TOKEN_HASH)
            .from(USER_AUTH_TOKENS)
            .where(USER_AUTH_TOKENS.USER_ID.eq(user.id()))
            .fetchSingle(USER_AUTH_TOKENS.TOKEN_HASH);
    assertThat(tokenHash).hasSize(64);

    SimpleMailMessage message = captureOnlyMessage();
    assertThat(message.getTo()).containsExactly(email);
    assertThat(message.getText()).contains("/verify-email#token=");
  }

  private static MockHttpServletRequestBuilder confirmRequest(String token) {
    return post("/auth/email/confirm")
        .contentType(MediaType.APPLICATION_JSON)
        .content("{\"token\":\"" + token + "\"}");
  }

  @Test
  void onlyTheOriginalBrowserAndDeliveredLinkCanActivateTheSubmittedPasswordOnce()
      throws Exception {
    String address = "browser@example.com";
    Cookie original = startRegistration(address, "Ж١# abc!");
    Cookie repeated = startRegistration(address, NEW_PASSWORD);
    String token = extractToken(captureOnlyMessage());
    User pending = userRepository.findByEmail(address).orElseThrow();
    assertThat(pending.passwordHash()).isNull();
    mockMvc
        .perform(
            post("/auth/login")
                .with(csrf())
                .contentType(MediaType.APPLICATION_JSON)
                .content(credentialsJson(address, "Ж١# abc!")))
        .andExpect(status().isUnauthorized());
    mockMvc.perform(confirmRequest(token).cookie(original)).andExpect(status().isForbidden());
    mockMvc
        .perform(confirmRequest(token).with(csrf()).cookie(repeated))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.verified").value(false));
    assertThat(countUnconsumedTokens(pending.id())).isOne();
    mockMvc
        .perform(confirmRequest(token).with(csrf()).cookie(original))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.verified").value(true))
        .andExpect(cookie().maxAge("registration", 0))
        .andExpect(cookie().doesNotExist(CookieService.ACCESS_TOKEN_COOKIE_NAME));
    assertThat(dsl.fetchCount(AUTH_SESSIONS)).isZero();
    assertThat(dsl.fetchCount(PENDING_REGISTRATIONS)).isZero();
    assertThat(
            passwordService.matches(
                "Ж١# abc!", userRepository.findById(pending.id()).orElseThrow().passwordHash()))
        .isTrue();
    mockMvc
        .perform(confirmRequest(token).with(csrf()).cookie(original))
        .andExpect(status().isBadRequest())
        .andExpect(jsonPath("$.code").value("INVALID_AUTH_TOKEN"));
    expectInvalidToken(token);
  }

  @Test
  void sameBrowserResendSwitchesTheShortcutOnlyOnDeliveryWithoutExtendingIt() throws Exception {
    String address = "same-browser@example.com";
    Cookie proof = startRegistration(address);
    String original = extractToken(captureOnlyMessage());
    reset(mailSender);
    var pending = dsl.selectFrom(PENDING_REGISTRATIONS).fetchSingle();
    resendVerification(address, proof)
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.ok").value(true))
        .andExpect(header().doesNotExist(HttpHeaders.SET_COOKIE));
    var queued = dsl.selectFrom(PENDING_REGISTRATIONS).fetchSingle();
    assertThat(queued.getMailId()).isNotEqualTo(pending.getMailId());
    assertThat(queued.getVerificationTokenHash().equals(pending.getVerificationTokenHash()))
        .isTrue();
    String resent = extractToken(captureOnlyMessage());
    assertThat(dsl.selectFrom(PENDING_REGISTRATIONS).fetchSingle().getExpiresAt())
        .isEqualTo(pending.getExpiresAt());
    mockMvc
        .perform(confirmRequest(original).with(csrf()).cookie(proof))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.verified").value(false));
    mockMvc
        .perform(confirmRequest(resent).with(csrf()))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.verified").value(false));
    mockMvc
        .perform(confirmRequest(resent).with(csrf()).cookie(proof))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.verified").value(true));
    assertThat(
            passwordService.matches(
                PASSWORD, userRepository.findByEmail(address).orElseThrow().passwordHash()))
        .isTrue();
    expectInvalidToken(original);
    expectInvalidToken(resent);
  }

  @Test
  void emailOnlyAndWrongAttemptResendsCannotAdoptThePendingPassword() throws Exception {
    String address = "isolated@example.com";
    Cookie previous = startRegistration(address);
    captureOnlyMessage();
    reset(mailSender);
    Cookie current = startRegistration(address, NEW_PASSWORD);
    String original = extractToken(captureOnlyMessage());
    reset(mailSender);

    resendVerification(address).andExpect(status().isOk());
    // Even a matching proof cannot adopt an already queued email-only intent.
    resendVerification(address, current).andExpect(status().isOk());
    String emailOnly = extractToken(captureOnlyMessage());
    reset(mailSender);
    resendVerification(address, previous).andExpect(status().isOk());
    String mismatched = extractToken(captureOnlyMessage());
    for (String token : List.of(emailOnly, mismatched)) {
      mockMvc
          .perform(confirmRequest(token).with(csrf()).cookie(current))
          .andExpect(status().isOk())
          .andExpect(jsonPath("$.verified").value(false));
    }
    mockMvc
        .perform(confirmRequest(original).with(csrf()).cookie(current))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.verified").value(true));
    expectInvalidToken(emailOnly);
    expectInvalidToken(mismatched);
  }

  @Test
  void otherBrowserOrExpiredProofCanOnlySetAFreshPasswordAndOldLinksCannotAdoptAnotherAttempt()
      throws Exception {
    String address = "other-browser@example.com";
    Cookie first = startRegistration(address);
    String earlier = extractToken(captureOnlyMessage());
    reset(mailSender);
    Cookie second = startRegistration(address, NEW_PASSWORD);
    var replacement = dsl.selectFrom(PENDING_REGISTRATIONS).fetchSingle();
    assertThat(replacement.getVerificationTokenHash()).isNull();
    String later = extractToken(captureOnlyMessage());
    for (var request :
        List.of(
            confirmRequest(earlier).cookie(first),
            confirmRequest(earlier).cookie(second),
            confirmRequest(later).cookie(first),
            confirmRequest(later))) {
      mockMvc
          .perform(request.with(csrf()))
          .andExpect(status().isOk())
          .andExpect(jsonPath("$.verified").value(false));
    }
    dsl.update(PENDING_REGISTRATIONS)
        .set(PENDING_REGISTRATIONS.EXPIRES_AT, OffsetDateTime.now().minusMinutes(1))
        .execute();
    reset(mailSender);
    resendVerification(address, second).andExpect(status().isOk());
    assertThat(dsl.selectFrom(PENDING_REGISTRATIONS).fetchSingle().getMailId())
        .isEqualTo(replacement.getMailId());
    String expiredProofResend = extractToken(captureOnlyMessage());
    mockMvc
        .perform(confirmRequest(expiredProofResend).with(csrf()).cookie(second))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.verified").value(false));
    mockMvc
        .perform(confirmRequest(later).with(csrf()).cookie(second))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.verified").value(false));
    User user = userRepository.findByEmail(address).orElseThrow();
    assertThat(user.passwordHash()).isNull();
    assertThat(user.emailVerifiedAt()).isNull();
    assertThat(countUnconsumedTokens(user.id())).isEqualTo(3);
    mockMvc
        .perform(verificationRequest(earlier, "Owner password 8").with(csrf()))
        .andExpect(status().isOk());
    String hash = userRepository.findById(user.id()).orElseThrow().passwordHash();
    assertThat(passwordService.matches("Owner password 8", hash)).isTrue();
    assertThat(passwordService.matches(PASSWORD, hash)).isFalse();
    assertThat(passwordService.matches(NEW_PASSWORD, hash)).isFalse();
    assertThat(dsl.fetchCount(PENDING_REGISTRATIONS)).isZero();
    expectInvalidToken(later);
    expectInvalidToken(expiredProofResend);
  }

  @Test
  void registrationRejectsInvalidPasswordsBeforeQuotaOrWork() throws Exception {
    String address = "invalid@example.com";
    for (String password : List.of("a123456", "No digits here", "12345678!", "x1\nabcdef")) {
      mockMvc
          .perform(
              registrationRequest(
                  mapper.writeValueAsString(Map.of("email", address, "password", password))))
          .andExpect(status().isBadRequest())
          .andExpect(jsonPath("$.fieldErrors[0].field").value("password"));
    }
    for (String password :
        List.of(
            "A1234567",
            "Abc12345",
            "12345678A",
            "Qwerty1234",
            "Passw0rd",
            "pAssword12",
            "OfferTrack1",
            "OFFERTRACK123!",
            "OfferTrack123456",
            "OfferTrack2026")) {
      mockMvc
          .perform(registrationRequest(credentialsJson(address, password)))
          .andExpect(status().isBadRequest())
          .andExpect(jsonPath("$.fieldErrors[0].message").value("Choose a less common password"));
    }
    for (String password : List.of("a".repeat(64) + "1", "x".repeat(12) + "1" + "😀".repeat(15))) {
      mockMvc
          .perform(registrationRequest(credentialsJson(address, password)))
          .andExpect(status().isBadRequest())
          .andExpect(jsonPath("$.fieldErrors.length()").value(1))
          .andExpect(jsonPath("$.fieldErrors[0].message").value("Password is too long"));
    }
    mockMvc.perform(registrationRequest(emailJson(address))).andExpect(status().isBadRequest());
    verifyNoInteractions(rateLimitGuard, passwordService, mailSender);
    assertThat(userRepository.findByEmail(address)).isEmpty();
  }

  @Test
  void duplicateAndConcurrentRegistrationStartsShareOnePendingUser() throws Exception {
    String email = "repeat@example.com";
    try (var pool = Executors.newFixedThreadPool(2)) {
      var ready = new CountDownLatch(2);
      var start = new CountDownLatch(1);
      var attempts =
          IntStream.range(0, 2)
              .mapToObj(
                  index ->
                      pool.submit(
                          () -> {
                            ready.countDown();
                            if (!start.await(5, TimeUnit.SECONDS))
                              throw new IllegalStateException("Start timed out");
                            startRegistration(email);
                            return null;
                          }))
              .toList();
      boolean bothReady = ready.await(5, TimeUnit.SECONDS);
      start.countDown();
      assertThat(bothReady).isTrue();
      for (var attempt : attempts) attempt.get(15, TimeUnit.SECONDS);
    }

    User pending = userRepository.findByEmail(email).orElseThrow();
    startRegistration(email);
    assertThat(dsl.fetchCount(USERS, USERS.EMAIL.eq(email))).isEqualTo(1);
    assertThat(userRepository.findByEmail(email).orElseThrow().equals(pending)).isTrue();
    assertThat(countUnconsumedTokens(pending.id())).isZero();
    verifyNoInteractions(mailSender);
    assertThat(dispatcher.dispatchOne()).isTrue();
    assertThat(dispatcher.dispatchOne()).isFalse();
    assertThat(countUnconsumedTokens(pending.id())).isEqualTo(1);
    verify(mailSender).send(any(SimpleMailMessage.class));
  }

  @Test
  void registrationAndResendKeepEstablishedAccountsUnchanged() throws Exception {
    var linked =
        authService.loginWithGoogle(
            new GoogleIdentity("existing", "google@example.com", null, true, "example.com"));
    var local = createVerifiedUser("verified@example.com");
    for (UUID id : List.of(local.id(), linked.response().user().id())) {
      User before = userRepository.findById(id).orElseThrow();
      startRegistration(before.email());
      assertThat(dsl.fetchCount(PENDING_REGISTRATIONS)).isZero();
      resendVerification(before.email())
          .andExpect(status().isOk())
          .andExpect(content().string("{\"ok\":true}"));
      assertThat(userRepository.findById(id).orElseThrow().equals(before)).isTrue();
      verify(rateLimitGuard).checkRegistration(before.email(), "127.0.0.1");
      verify(rateLimitGuard).checkVerificationResend(before.email(), "127.0.0.1");
    }
    assertThat(dsl.fetchCount(USER_AUTH_TOKENS)).isZero();
    assertThat(dsl.fetchCount(AUTH_SESSIONS)).isEqualTo(1);
    verifyNoInteractions(mailSender);
  }

  @Test
  void verificationDeliveryFailurePreservesNewUserAndEarlierLinks() throws Exception {
    String address = "pending@example.com";
    Cookie proof = startRegistration(address);
    String original = extractToken(captureOnlyMessage());
    User before = userRepository.findByEmail(address).orElseThrow();
    doThrow(new MailSendException("synthetic delivery failure"))
        .when(mailSender)
        .send(any(SimpleMailMessage.class));

    mockMvc
        .perform(registrationRequest(credentialsJson("undelivered@example.com")))
        .andExpect(status().isOk());
    resendVerification(address, proof).andExpect(status().isOk());
    assertThat(dispatcher.dispatchOne()).isTrue();
    assertThat(dispatcher.dispatchOne()).isTrue();

    assertThat(userRepository.findByEmail("undelivered@example.com")).isPresent();
    assertThat(userRepository.findById(before.id()).orElseThrow().equals(before)).isTrue();
    assertThat(dsl.fetchCount(USER_AUTH_TOKENS)).isEqualTo(1);
    assertThat(countUnconsumedTokens(before.id())).isEqualTo(1);
    mockMvc
        .perform(confirmRequest(original).with(csrf()).cookie(proof))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.verified").value(true));
  }

  @Test
  void validationRunsBeforeRegistrationQuotaAndValidBodiesConsumeQuota() throws Exception {
    mockMvc
        .perform(
            post("/auth/register")
                .with(csrf())
                .contentType(MediaType.APPLICATION_JSON)
                .content(credentialsJson("not-an-email")))
        .andExpect(status().isBadRequest());

    mockMvc
        .perform(
            registrationRequest(
                credentialsJson(
                    "limit@"
                        + "a".repeat(62)
                        + "."
                        + "b".repeat(62)
                        + "."
                        + "c".repeat(62)
                        + "."
                        + "d".repeat(62))))
        .andExpect(status().isBadRequest())
        .andExpect(
            jsonPath("$.fieldErrors[*].message", hasItem("Email must be at most 255 characters")));

    verifyNoInteractions(rateLimitGuard);

    mockMvc
        .perform(
            post("/auth/register")
                .with(csrf())
                .contentType(MediaType.APPLICATION_JSON)
                .content(credentialsJson("quota@example.com")))
        .andExpect(status().isOk());

    verify(rateLimitGuard).checkRegistration("quota@example.com", "127.0.0.1");
  }

  @Test
  void malformedJsonDoesNotConsumeEndpointQuota() throws Exception {
    mockMvc
        .perform(
            post("/auth/login").with(csrf()).contentType(MediaType.APPLICATION_JSON).content("{"))
        .andExpect(status().isBadRequest());

    verifyNoInteractions(rateLimitGuard);
  }

  @Test
  void deniedLoginReturnsStableRateLimitContractBeforeAuthentication() throws Exception {
    createVerifiedUser("limited@example.com");
    org.mockito.Mockito.clearInvocations(passwordService);
    doThrow(new RateLimitExceededException(37))
        .doThrow(new RateLimitServiceUnavailableException())
        .when(rateLimitGuard)
        .checkLogin("limited@example.com", "127.0.0.1");

    mockMvc
        .perform(
            post("/auth/login")
                .with(csrf())
                .contentType(MediaType.APPLICATION_JSON)
                .content(credentialsJson("limited@example.com")))
        .andExpect(status().isTooManyRequests())
        .andExpect(header().string(HttpHeaders.RETRY_AFTER, "37"))
        .andExpect(jsonPath("$.code").value("RATE_LIMITED"))
        .andExpect(cookie().doesNotExist(CookieService.ACCESS_TOKEN_COOKIE_NAME));
    mockMvc
        .perform(
            post("/auth/login")
                .with(csrf())
                .contentType(MediaType.APPLICATION_JSON)
                .content(credentialsJson("limited@example.com")))
        .andExpect(status().isServiceUnavailable())
        .andExpect(jsonPath("$.code").value("RATE_LIMIT_SERVICE_UNAVAILABLE"))
        .andExpect(cookie().doesNotExist(CookieService.ACCESS_TOKEN_COOKIE_NAME));
    verifyNoInteractions(passwordService);
  }

  @Test
  void loginBoundsInputAndKeepsShortLegacyPasswordsUsable() throws Exception {
    var user =
        userRepository.createUser("legacy-login@example.com", passwordService.hash("legacy"), null);
    userRepository.markEmailVerified(user.id(), OffsetDateTime.now());
    org.mockito.Mockito.clearInvocations(passwordService);
    for (String body :
        List.of(
            credentialsJson("a".repeat(244) + "@example.com", "legacy"),
            credentialsJson(user.email(), "x".repeat(73)),
            credentialsJson(user.email(), "x".repeat(13) + "😀".repeat(15)))) {
      mockMvc
          .perform(
              post("/auth/login")
                  .with(csrf())
                  .contentType(MediaType.APPLICATION_JSON)
                  .content(body))
          .andExpect(status().isBadRequest())
          .andExpect(jsonPath("$.code").value("VALIDATION_ERROR"));
    }
    verifyNoInteractions(rateLimitGuard, passwordService);
    mockMvc
        .perform(
            post("/auth/login")
                .with(csrf())
                .contentType(MediaType.APPLICATION_JSON)
                .content(credentialsJson(user.email(), "legacy")))
        .andExpect(status().isOk());
    verify(passwordService).matches("legacy", user.passwordHash());
  }

  @Test
  void verificationAndResetAcceptValidPasswordsWithoutChangingTheirContents() throws Exception {
    var valid =
        List.of(
            "X1234567",
            "Ж١" + "😀".repeat(6),
            "x".repeat(63) + "1",
            "x".repeat(11) + "1" + "😀".repeat(15),
            " a phrase 8! ",
            "offertrackpassword longer phrase 8");
    for (String candidate : valid) {
      var pending = registerViaApi(UUID.randomUUID() + "@example.com");
      var existing = createVerifiedUser(UUID.randomUUID() + "@example.com");
      String resetToken = authTokenService.createPasswordResetToken(existing.id());
      mockMvc
          .perform(verificationRequest(pending.token(), candidate).with(csrf()))
          .andExpect(status().isOk());
      resetPasswordViaApi(resetToken, candidate);
      for (UUID id : List.of(pending.userId(), existing.id())) {
        assertThat(
                passwordService.matches(
                    candidate, userRepository.findById(id).orElseThrow().passwordHash()))
            .isTrue();
      }
      reset(mailSender);
      assertThat(dispatcher.dispatchOne()).isTrue();
      var notice = captureOnlyMessage();
      assertThat(notice.getSubject()).isEqualTo("Your OfferTrack password changed");
      assertThat(notice.getText()).doesNotContain("token=", candidate, resetToken);
      reset(mailSender);
    }
  }

  @Test
  void verificationAndResetRejectInvalidPasswordsAndLeaveLinksUsable() throws Exception {
    var pending = registerViaApi("line-break-verification@example.com");
    var existing = createVerifiedUser("line-break-reset@example.com");
    String resetToken = authTokenService.createPasswordResetToken(existing.id());
    org.mockito.Mockito.clearInvocations(passwordService, rateLimitGuard);

    // Values go directly into the JSON fixture, including escaped line breaks and a lone surrogate.
    var invalid =
        Map.ofEntries(
            Map.entry("a123456", "Use at least 8 characters"),
            Map.entry("x1" + "😀".repeat(5), "Use at least 8 characters"),
            Map.entry("x".repeat(64) + "1", "Password is too long"),
            Map.entry("x".repeat(12) + "1" + "😀".repeat(15), "Password is too long"),
            Map.entry("12345678!", "Include at least 1 letter"),
            Map.entry("long enough", "Include at least 1 number"),
            Map.entry("OfFeRtRaCk123456", "Choose a less common password"),
            Map.entry("Password1", "Choose a less common password"),
            Map.entry("OfferTrackPassword", "Include at least 1 number"),
            Map.entry("1234567890123456", "Include at least 1 letter"),
            Map.entry(" ".repeat(15), "Include at least 1 letter"),
            Map.entry("\u00a0".repeat(15), "Include at least 1 letter"),
            Map.entry("\\uD800" + "x".repeat(15), "Password must contain valid Unicode"),
            Map.entry("synthetic\\r passphrase 1", "Password must not contain line breaks"),
            Map.entry("synthetic\\n passphrase 1", "Password must not contain line breaks"),
            Map.entry("synthetic\\r\\n passphrase 1", "Password must not contain line breaks"));
    for (var rejected : invalid.entrySet()) {
      for (String path : List.of("/auth/email/verify", "/auth/password/reset")) {
        String token = path.endsWith("verify") ? pending.token() : resetToken;
        mockMvc
            .perform(
                post(path)
                    .with(csrf())
                    .contentType(MediaType.APPLICATION_JSON)
                    .content(passwordResetJson(token, rejected.getKey())))
            .andExpect(status().isBadRequest())
            .andExpect(jsonPath("$.code").value("VALIDATION_ERROR"))
            .andExpect(
                jsonPath("$.fieldErrors[?(@.field == 'newPassword')].message")
                    .value(hasItem(rejected.getValue())));
      }
    }

    verifyNoInteractions(rateLimitGuard, passwordService);
    assertThat(countUnconsumedTokens(pending.userId())).isEqualTo(1);
    assertThat(userRepository.findById(pending.userId()).orElseThrow().passwordHash()).isNull();
    assertThat(countActivePasswordResetTokens(existing.id())).isEqualTo(1);
    assertThat(
            userRepository
                .findById(existing.id())
                .orElseThrow()
                .passwordHash()
                .equals(existing.passwordHash()))
        .isTrue();

    String accepted = " a round trip passphrase 1😀 ";
    mockMvc
        .perform(verificationRequest(pending.token(), accepted).with(csrf()))
        .andExpect(status().isOk());
    resetPasswordViaApi(resetToken, accepted);
    for (UUID id : List.of(pending.userId(), existing.id())) {
      assertThat(
              passwordService.matches(
                  accepted, userRepository.findById(id).orElseThrow().passwordHash()))
          .isTrue();
    }
  }

  @Test
  void legacyLoginRetainsEmbeddedLineBreaks() throws Exception {
    String legacyPassword = "legacy\r\npassword";
    var user =
        userRepository.createUser(
            "legacy-line-break@example.com", passwordService.hash(legacyPassword), null);
    userRepository.markEmailVerified(user.id(), OffsetDateTime.now());
    mockMvc
        .perform(
            post("/auth/login")
                .with(csrf())
                .contentType(MediaType.APPLICATION_JSON)
                .content(
                    mapper.writeValueAsString(
                        Map.of("email", user.email(), "password", legacyPassword))))
        .andExpect(status().isOk());
  }

  @Test
  void deniedFirstLinkLeavesPendingCredentialsSessionsAndTokensUntouched() {
    var pending = createUnverifiedUser("pending-third-party@example.com");
    authTokenService.createEmailVerificationToken(pending.id());
    authTokenService.createPasswordResetToken(pending.id());
    assertThatThrownBy(
            () ->
                authService.loginWithGoogle(
                    new GoogleIdentity("unlinked", pending.email(), "Google User", true, null)))
        .isInstanceOf(com.offertrack.auth.AuthenticationRequiredException.class);
    assertThat(userRepository.findById(pending.id()).orElseThrow().equals(pending)).isTrue();
    assertThat(countUnconsumedTokens(pending.id())).isEqualTo(2);
    assertThat(dsl.fetchCount(AUTH_SESSIONS)).isZero();
    assertThat(dsl.fetchCount(org.jooq.impl.DSL.table("user_identities"))).isZero();
  }

  @Test
  void gmailAliasesRemainDistinctAndLinkedSubjectIgnoresNonAuthoritativeEmail() {
    var first =
        authService.loginWithGoogle(
            new GoogleIdentity("first", "User@gmail.com", null, true, null));
    var alias =
        authService.loginWithGoogle(
            new GoogleIdentity("second", "User+alias@gmail.com", null, true, null));
    assertThat(first.response().user().id()).isNotEqualTo(alias.response().user().id());
    var repeated =
        authService.loginWithGoogle(
            new GoogleIdentity("first", "third-party@example.com", null, true, null));
    assertThat(repeated.response().user().id()).isEqualTo(first.response().user().id());
    assertThat(repeated.response().user().email()).isEqualTo("user@gmail.com");
  }

  @Test
  void googleLoginCreatesVerifiedOauthUserWithNullPasswordHash() {
    AuthService.AuthResult result =
        authService.loginWithGoogle(
            new com.offertrack.auth.GoogleIdentity(
                "test-subject", "  New.Google@Example.COM ", "Google User", true, "example.com"));

    User user = userRepository.findByEmail("new.google@example.com").orElseThrow();
    assertThat(result.response().user().id()).isEqualTo(user.id());
    assertThat(result.response().user().email()).isEqualTo("new.google@example.com");
    assertThat(result.accessToken()).isNotBlank();
    assertThat(user.passwordHash()).isNull();
    assertThat(user.name()).isEqualTo("Google User");
    assertThat(user.emailVerifiedAt()).isNotNull();
  }

  @Test
  void concurrentGoogleFirstLoginCreatesSingleVerifiedOauthUser() throws Exception {
    int attempts = 8;
    ExecutorService executor = Executors.newFixedThreadPool(attempts);
    CountDownLatch ready = new CountDownLatch(attempts);
    CountDownLatch start = new CountDownLatch(1);

    try {
      List<Future<AuthService.AuthResult>> futures =
          IntStream.range(0, attempts)
              .mapToObj(
                  ignored ->
                      executor.submit(
                          () -> {
                            ready.countDown();
                            start.await();
                            return authService.loginWithGoogle(
                                new com.offertrack.auth.GoogleIdentity(
                                    "race-subject",
                                    "Race.Google@Example.com",
                                    "Race User",
                                    true,
                                    "example.com"));
                          }))
              .toList();

      assertThat(ready.await(5, TimeUnit.SECONDS)).isTrue();
      start.countDown();

      List<AuthService.AuthResult> results = new ArrayList<>();
      for (Future<AuthService.AuthResult> future : futures) {
        results.add(future.get(10, TimeUnit.SECONDS));
      }

      UUID userId = results.getFirst().response().user().id();
      assertThat(results).allMatch(result -> result.response().user().id().equals(userId));

      assertThat(dsl.fetchCount(USERS, USERS.EMAIL.eq("race.google@example.com"))).isEqualTo(1);
      User user = userRepository.findByEmail("race.google@example.com").orElseThrow();
      assertThat(user.id()).isEqualTo(userId);
      assertThat(user.passwordHash()).isNull();
      assertThat(user.emailVerifiedAt()).isNotNull();
    } finally {
      executor.shutdownNow();
    }
  }

  @Test
  void googleLoginReusesExistingNormalizedEmailWithoutCreatingDuplicate() {
    User existingUser = createVerifiedUser("same@example.com");

    AuthService.AuthResult result =
        authService.loginWithGoogle(
            new com.offertrack.auth.GoogleIdentity(
                "test-subject", " SAME@example.com ", "Google Name", true, "example.com"));

    assertThat(result.response().user().id()).isEqualTo(existingUser.id());
    assertThat(dsl.fetchCount(USERS, USERS.EMAIL.eq("same@example.com"))).isEqualTo(1);
    assertThat(userRepository.findByEmail("same@example.com").orElseThrow().name())
        .isEqualTo("Test User");
  }

  @Test
  void googleLoginMarksExistingUnverifiedUserVerified() {
    User existingUser = createUnverifiedUser("unverified-google@example.com");

    AuthService.AuthResult result =
        authService.loginWithGoogle(
            new com.offertrack.auth.GoogleIdentity(
                "test-subject",
                "unverified-google@example.com",
                "Google Name",
                true,
                "example.com"));

    User updatedUser = userRepository.findByEmail("unverified-google@example.com").orElseThrow();
    assertThat(result.response().user().id()).isEqualTo(existingUser.id());
    assertThat(updatedUser.emailVerifiedAt()).isNotNull();
    assertThat(updatedUser.passwordHash()).isNull();
    assertThat(updatedUser.name()).isEqualTo("Google Name");
  }

  @Test
  void googleLoginRejectsInvalidInputWithoutChangingUsers() {
    User existingUser = createUnverifiedUser("unchanged-google@example.com");
    int userCountBefore = dsl.fetchCount(USERS);

    assertThatThrownBy(
            () ->
                authService.loginWithGoogle(
                    new com.offertrack.auth.GoogleIdentity(
                        "test-subject", null, "Missing Email", true, "example.com")))
        .isInstanceOf(com.offertrack.auth.AuthenticationRequiredException.class);
    assertThatThrownBy(
            () ->
                authService.loginWithGoogle(
                    new com.offertrack.auth.GoogleIdentity(
                        "test-subject", " ", "Missing Email", true, "example.com")))
        .isInstanceOf(com.offertrack.auth.AuthenticationRequiredException.class);
    assertThatThrownBy(
            () ->
                authService.loginWithGoogle(
                    new com.offertrack.auth.GoogleIdentity(
                        "test-subject", "new-unverified-google@example.com", "Name", false, null)))
        .isInstanceOf(com.offertrack.auth.AuthenticationRequiredException.class);
    assertThatThrownBy(
            () ->
                authService.loginWithGoogle(
                    new com.offertrack.auth.GoogleIdentity(
                        "test-subject", "unchanged-google@example.com", "Name", false, null)))
        .isInstanceOf(com.offertrack.auth.AuthenticationRequiredException.class);

    User unchangedUser = userRepository.findByEmail("unchanged-google@example.com").orElseThrow();
    assertThat(dsl.fetchCount(USERS)).isEqualTo(userCountBefore);
    assertThat(unchangedUser.id()).isEqualTo(existingUser.id());
    assertThat(unchangedUser.emailVerifiedAt()).isNull();
  }

  @Test
  void plusAliasEmailsAreDistinctForVerificationAndPasswordReset() throws Exception {
    String baseEmail = "john@example.com";
    String aliasEmail = "john+1@example.com";

    mockMvc
        .perform(
            post("/auth/register")
                .with(csrf())
                .contentType(MediaType.APPLICATION_JSON)
                .content(credentialsJson(baseEmail)))
        .andExpect(status().isOk());
    mockMvc
        .perform(
            post("/auth/register")
                .with(csrf())
                .contentType(MediaType.APPLICATION_JSON)
                .content(credentialsJson(aliasEmail)))
        .andExpect(status().isOk());

    User baseUser = userRepository.findByEmail(baseEmail).orElseThrow();
    User aliasUser = userRepository.findByEmail(aliasEmail).orElseThrow();
    assertThat(baseUser.id()).isNotEqualTo(aliasUser.id());
    assertThat(baseUser.emailVerifiedAt()).isNull();
    assertThat(aliasUser.emailVerifiedAt()).isNull();

    List<SimpleMailMessage> registrationMessages = captureMessages(2);
    assertThat(registrationMessages.get(0).getTo()).containsExactly(baseEmail);
    assertThat(registrationMessages.get(1).getTo()).containsExactly(aliasEmail);

    String aliasVerificationToken = extractToken(registrationMessages.get(1));
    completeViaApi(aliasVerificationToken);

    assertThat(userRepository.findByEmail(baseEmail).orElseThrow().emailVerifiedAt()).isNull();
    assertThat(userRepository.findByEmail(aliasEmail).orElseThrow().emailVerifiedAt()).isNotNull();
    completeViaApi(extractToken(registrationMessages.get(0)));

    reset(mailSender);
    mockMvc
        .perform(
            post("/auth/password/forgot")
                .with(csrf())
                .contentType(MediaType.APPLICATION_JSON)
                .content(emailJson(baseEmail)))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.ok").value(true));

    SimpleMailMessage resetMessage = captureOnlyMessage();
    assertThat(resetMessage.getTo()).containsExactly(baseEmail);
    assertThat(resetMessage.getText()).contains("/reset-password#token=");

    resetPasswordViaApi(extractToken(resetMessage), NEW_PASSWORD);

    User updatedBaseUser = userRepository.findByEmail(baseEmail).orElseThrow();
    User unchangedAliasUser = userRepository.findByEmail(aliasEmail).orElseThrow();
    assertThat(passwordService.matches(NEW_PASSWORD, updatedBaseUser.passwordHash())).isTrue();
    assertThat(passwordService.matches(PASSWORD, unchangedAliasUser.passwordHash())).isTrue();
    assertThat(passwordService.matches(NEW_PASSWORD, unchangedAliasUser.passwordHash())).isFalse();
  }

  @Test
  void loginBlocksUnverifiedUsersWithEmailNotVerifiedCode() throws Exception {
    createUnverifiedUser("blocked@example.com");

    mockMvc
        .perform(
            post("/auth/login")
                .with(csrf())
                .contentType(MediaType.APPLICATION_JSON)
                .content(credentialsJson("blocked@example.com")))
        .andExpect(status().isForbidden())
        .andExpect(jsonPath("$.code").value("EMAIL_NOT_VERIFIED"))
        .andExpect(cookie().doesNotExist(CookieService.ACCESS_TOKEN_COOKIE_NAME));
  }

  @Test
  void loginReturnsIdenticalInvalidCredentialsForUnknownPasswordlessAndWrongPassword()
      throws Exception {
    User user = createVerifiedUser("oauth-only@example.com");
    setPasswordHash(user.id(), null);
    User local = createVerifiedUser("local@example.com");
    org.mockito.Mockito.clearInvocations(passwordService);
    String wrong = "😀".repeat(18); // Exactly 72 UTF-8 bytes.
    for (String email : List.of("oauth-only@example.com", "unknown@example.com", local.email())) {
      mockMvc
          .perform(
              post("/auth/login")
                  .with(csrf())
                  .contentType(MediaType.APPLICATION_JSON)
                  .content(credentialsJson(email, wrong)))
          .andExpect(status().isUnauthorized())
          .andExpect(jsonPath("$.code").value("REQUEST_FAILED"))
          .andExpect(jsonPath("$.message").value("Invalid email or password"))
          .andExpect(cookie().doesNotExist(CookieService.ACCESS_TOKEN_COOKIE_NAME))
          .andExpect(cookie().doesNotExist(CookieService.REFRESH_TOKEN_COOKIE_NAME));
    }
    verify(passwordService, times(2)).matches(wrong, null);
    verify(passwordService).matches(wrong, local.passwordHash());
    org.mockito.Mockito.verifyNoMoreInteractions(passwordService);
  }

  @Test
  void verifyEmailWithValidTokenSetsEmailVerifiedAtAndConsumesToken() throws Exception {
    RegistrationResult registration = registerViaApi("verify@example.com");

    completeViaApi(registration.token());

    User user = userRepository.findByEmail("verify@example.com").orElseThrow();
    assertThat(user.emailVerifiedAt()).isNotNull();
    assertThat(passwordService.matches(PASSWORD, user.passwordHash())).isTrue();
    assertThat(dsl.fetchCount(AUTH_SESSIONS, AUTH_SESSIONS.USER_ID.eq(user.id()))).isZero();

    OffsetDateTime consumedAt =
        dsl.select(USER_AUTH_TOKENS.CONSUMED_AT)
            .from(USER_AUTH_TOKENS)
            .where(USER_AUTH_TOKENS.USER_ID.eq(registration.userId()))
            .fetchSingle(USER_AUTH_TOKENS.CONSUMED_AT);
    assertThat(consumedAt).isNotNull();
  }

  @Test
  void completionReplacesLegacyCredentialsAndConsumesAllOutstandingRecoveryLinks()
      throws Exception {
    User before = createUnverifiedUser("legacy-pending@example.com");
    String first = authTokenService.createEmailVerificationToken(before.id());
    mockMvc
        .perform(confirmRequest(first).with(csrf()))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.verified").value(false));
    resendVerification(before.email()).andExpect(status().isOk());
    String resent = extractToken(captureOnlyMessage());
    String staleReset = authTokenService.createPasswordResetToken(before.id());

    // Resend leaves the original link usable.
    mockMvc
        .perform(verificationRequest(first, NEW_PASSWORD).with(csrf()))
        .andExpect(status().isOk())
        .andExpect(content().string("{\"verified\":true}"))
        .andExpect(header().doesNotExist(HttpHeaders.SET_COOKIE));
    User completed = userRepository.findById(before.id()).orElseThrow();
    assertThat(completed.name()).isNull();
    assertThat(completed.emailVerifiedAt()).isNotNull();
    assertThat(countUnconsumedTokens(before.id())).isZero();
    expectInvalidToken(resent);
    expectInvalidPasswordResetToken(staleReset);
    mockMvc
        .perform(
            post("/auth/login")
                .with(csrf())
                .contentType(MediaType.APPLICATION_JSON)
                .content(credentialsJson(before.email(), PASSWORD)))
        .andExpect(status().isUnauthorized());
    mockMvc
        .perform(
            post("/auth/login")
                .with(csrf())
                .contentType(MediaType.APPLICATION_JSON)
                .content(credentialsJson(before.email(), NEW_PASSWORD)))
        .andExpect(status().isOk());
  }

  @Test
  void oldClientsInvalidFieldsAndMissingCsrfLeaveCompletionLinkUsable() throws Exception {
    var pending = registerViaApi("validation@example.com");
    mockMvc
        .perform(verificationRequest(pending.token(), NEW_PASSWORD))
        .andExpect(status().isForbidden());
    for (String body :
        List.of(
            "{\"token\":\"" + pending.token() + "\"}",
            passwordResetJson(pending.token(), "Password1" + "😀".repeat(16)),
            "{\"token\":\""
                + pending.token()
                + "\",\"newPassword\":\"new synthetic passphrase 2\",\"name\":\""
                + "a".repeat(101)
                + "\"}")) {
      mockMvc
          .perform(
              post("/auth/email/verify")
                  .with(csrf())
                  .contentType(MediaType.APPLICATION_JSON)
                  .content(body))
          .andExpect(status().isBadRequest())
          .andExpect(jsonPath("$.code").value("VALIDATION_ERROR"));
    }
    verify(rateLimitGuard, times(0)).checkEmailVerification(any(), any());
    assertThat(countUnconsumedTokens(pending.userId())).isEqualTo(1);
    mockMvc
        .perform(
            post("/auth/email/verify")
                .with(csrf())
                .contentType(MediaType.APPLICATION_JSON)
                .content(
                    "{\"token\":\""
                        + pending.token()
                        + "\",\"newPassword\":\"new synthetic passphrase 2\",\"name\":\"New User\"}"))
        .andExpect(status().isOk());
    assertThat(userRepository.findById(pending.userId()).orElseThrow().name())
        .isEqualTo("New User");
  }

  @Test
  void verificationRateLimitAndUnavailableStoreLeaveTokenUsable() throws Exception {
    var pending = registerViaApi("verification-quota@example.com");
    doThrow(new RateLimitExceededException(21))
        .doThrow(new RateLimitServiceUnavailableException())
        .when(rateLimitGuard)
        .checkEmailVerification(pending.token(), "127.0.0.1");

    mockMvc
        .perform(verificationRequest(pending.token(), NEW_PASSWORD).with(csrf()))
        .andExpect(status().isTooManyRequests())
        .andExpect(header().string(HttpHeaders.RETRY_AFTER, "21"))
        .andExpect(jsonPath("$.code").value("RATE_LIMITED"));
    mockMvc
        .perform(verificationRequest(pending.token(), NEW_PASSWORD).with(csrf()))
        .andExpect(status().isServiceUnavailable())
        .andExpect(jsonPath("$.code").value("RATE_LIMIT_SERVICE_UNAVAILABLE"));
    assertThat(countUnconsumedTokens(pending.userId())).isEqualTo(1);
    reset(rateLimitGuard);
    completeViaApi(pending.token());
  }

  @Test
  void verifyEmailRejectsInvalidExpiredAndConsumedTokens() throws Exception {
    expectInvalidToken("not-a-valid-token");

    User expiredUser = createUnverifiedUser("expired@example.com");
    String expiredToken = authTokenService.createEmailVerificationToken(expiredUser.id());
    dsl.update(USER_AUTH_TOKENS)
        .set(USER_AUTH_TOKENS.EXPIRES_AT, OffsetDateTime.now().minusMinutes(1))
        .where(USER_AUTH_TOKENS.USER_ID.eq(expiredUser.id()))
        .execute();
    expectInvalidToken(expiredToken);

    User wrongPurpose = createUnverifiedUser("wrong-purpose@example.com");
    expectInvalidToken(authTokenService.createPasswordResetToken(wrongPurpose.id()));
    User verified = createVerifiedUser("already-verified@example.com");
    expectInvalidToken(authTokenService.createEmailVerificationToken(verified.id()));

    RegistrationResult consumed = registerViaApi("consumed@example.com");
    completeViaApi(consumed.token());
    expectInvalidToken(consumed.token());
  }

  @Test
  void resendVerificationReturnsGenericResponseForUnknownEmail() throws Exception {
    mockMvc
        .perform(
            post("/auth/email/verification/resend")
                .with(csrf())
                .contentType(MediaType.APPLICATION_JSON)
                .content("{\"email\":\"unknown@example.com\"}"))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.ok").value(true));

    verifyNoInteractions(mailSender);
  }

  @Test
  void resendVerificationSendsNewTokenForExistingUnverifiedUser() throws Exception {
    User user = createUnverifiedUser("resend@example.com");

    for (int i = 0; i < 2; i++) {
      resendVerification(user.email())
          .andExpect(status().isOk())
          .andExpect(jsonPath("$.ok").value(true));
      assertThat(dispatcher.dispatchOne()).isTrue();
    }

    assertThat(dsl.fetchCount(USER_AUTH_TOKENS, USER_AUTH_TOKENS.USER_ID.eq(user.id())))
        .isEqualTo(2);
    verify(mailSender, times(2)).send(org.mockito.ArgumentMatchers.any(SimpleMailMessage.class));
  }

  @Test
  void forgotPasswordReturnsGenericResponseForUnknownPasswordlessOrPendingAccounts()
      throws Exception {
    var googleUser =
        authService
            .loginWithGoogle(
                new GoogleIdentity(
                    "forgot-subject", "google@example.com", null, true, "example.com"))
            .response()
            .user();
    var legacyUser =
        userRepository
            .insertVerifiedOAuthUserIfAbsent("legacy@example.com", "Legacy", OffsetDateTime.now())
            .orElseThrow();
    authTokenService.createPasswordResetToken(googleUser.id());
    authTokenService.createPasswordResetToken(legacyUser.id());
    User pending = createUnverifiedUser("legacy-pending@example.com");
    authTokenService.createPasswordResetToken(pending.id());
    userRepository.insertPendingIfAbsent("pending@example.com", OffsetDateTime.now());

    for (String email :
        List.of(
            "GOOGLE@example.com",
            legacyUser.email(),
            pending.email(),
            "pending@example.com",
            "unknown@example.com")) {
      mockMvc
          .perform(
              post("/auth/password/forgot")
                  .with(csrf())
                  .contentType(MediaType.APPLICATION_JSON)
                  .content(emailJson(email)))
          .andExpect(status().isOk())
          .andExpect(content().string("{\"ok\":true}"));
    }

    assertThat(dsl.fetchCount(USER_AUTH_TOKENS)).isEqualTo(3);
    assertThat(countActivePasswordResetTokens(googleUser.id())).isEqualTo(1);
    assertThat(countActivePasswordResetTokens(legacyUser.id())).isEqualTo(1);
    assertThat(countActivePasswordResetTokens(pending.id())).isEqualTo(1);
    verifyNoInteractions(mailSender);
  }

  @Test
  void forgotPasswordReplacesOutstandingTokenAndSendsEmailForMixedAccount() throws Exception {
    User user = createVerifiedUser("forgot@example.com");
    authService.loginWithGoogle(
        new GoogleIdentity("mixed-subject", user.email(), null, true, "example.com"));
    authTokenService.createPasswordResetToken(user.id());

    mockMvc
        .perform(
            post("/auth/password/forgot")
                .with(csrf())
                .contentType(MediaType.APPLICATION_JSON)
                .content(emailJson("forgot@example.com")))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.ok").value(true));

    assertThat(countPasswordResetTokens(user.id())).isEqualTo(1);
    verifyNoInteractions(mailSender);
    assertThat(dispatcher.dispatchOne()).isTrue();
    assertThat(countPasswordResetTokens(user.id())).isEqualTo(2);
    assertThat(countActivePasswordResetTokens(user.id())).isEqualTo(1);

    String tokenHash =
        dsl.select(USER_AUTH_TOKENS.TOKEN_HASH)
            .from(USER_AUTH_TOKENS)
            .where(USER_AUTH_TOKENS.USER_ID.eq(user.id()))
            .and(USER_AUTH_TOKENS.PURPOSE.eq(AuthTokenPurpose.PASSWORD_RESET.value()))
            .and(USER_AUTH_TOKENS.CONSUMED_AT.isNull())
            .fetchSingle(USER_AUTH_TOKENS.TOKEN_HASH);
    assertThat(tokenHash).hasSize(64);

    SimpleMailMessage message = captureOnlyMessage();
    assertThat(message.getTo()).containsExactly("forgot@example.com");
    assertThat(message.getText()).contains("/reset-password#token=");
  }

  @Test
  void rejectedOutboxInsertRollsBackNewRegistration() throws Exception {
    dsl.execute(
        "create function test_reject_mail() returns trigger language plpgsql as $$ begin raise exception 'synthetic rejection'; end $$");
    dsl.execute(
        "create constraint trigger test_reject_mail after insert on auth_mail_outbox deferrable initially deferred for each row execute function test_reject_mail()");
    try {
      mockMvc
          .perform(registrationRequest(credentialsJson("outbox-rollback@example.com")))
          .andExpect(status().isServiceUnavailable())
          .andExpect(jsonPath("$.code").value("AUTH_SERVICE_UNAVAILABLE"));
    } finally {
      dsl.execute("drop trigger test_reject_mail on auth_mail_outbox");
      dsl.execute("drop function test_reject_mail()");
    }
    assertThat(userRepository.findByEmail("outbox-rollback@example.com")).isEmpty();
    assertThat(dsl.fetchCount(com.offertrack.jooq.generated.tables.AuthMailOutbox.AUTH_MAIL_OUTBOX))
        .isZero();
    verifyNoInteractions(mailSender);
  }

  @Test
  void acceptedCandidateWithFailedFinalizationLeavesOldLinkAndRecoversAfterLease()
      throws Exception {
    User user = createVerifiedUser("activation-rollback@example.com");
    String old = authTokenService.createPasswordResetToken(user.id());
    authService.forgotPassword(new com.offertrack.auth.dto.ForgotPasswordRequest(user.email()));
    dsl.execute(
        "create function test_reject_activation() returns trigger language plpgsql as $$ begin if new.state = 'COMPLETE' then raise exception 'synthetic rejection'; end if; return new; end $$");
    dsl.execute(
        "create constraint trigger test_reject_activation after update on auth_mail_outbox deferrable initially deferred for each row execute function test_reject_activation()");
    try {
      assertThatThrownBy(dispatcher::dispatchOne).isInstanceOf(RuntimeException.class);
    } finally {
      dsl.execute("drop trigger test_reject_activation on auth_mail_outbox");
      dsl.execute("drop function test_reject_activation()");
    }
    String rejectedCandidate = extractToken(captureOnlyMessage());
    expectInvalidPasswordResetToken(rejectedCandidate);
    assertThat(authTokenService.findUser(old, AuthTokenPurpose.PASSWORD_RESET))
        .isEqualTo(user.id());
    dsl.execute(
        "update auth_mail_outbox set lease_until = now() - interval '1 second' where state = 'CLAIMED'");
    reset(mailSender);
    assertThat(dispatcher.dispatchOne()).isTrue();
    String activatedCandidate = extractToken(captureOnlyMessage());
    assertThat(activatedCandidate.equals(rejectedCandidate)).isFalse();
    expectInvalidPasswordResetToken(old);
    resetPasswordViaApi(activatedCandidate, NEW_PASSWORD);
  }

  @Test
  void expiredAttemptCannotCancelRecoverableIntentAfterSmtpAcceptance() throws Exception {
    User user = createVerifiedUser("lease-fence@example.com");
    String old = authTokenService.createPasswordResetToken(user.id());
    authService.forgotPassword(new com.offertrack.auth.dto.ForgotPasswordRequest(user.email()));
    var entered = new CountDownLatch(1);
    var release = new CountDownLatch(1);
    var stale = new java.util.concurrent.atomic.AtomicReference<String>();
    org.mockito.Mockito.doAnswer(
            invocation -> {
              stale.set(extractToken(invocation.getArgument(0)));
              entered.countDown();
              assertThat(release.await(10, TimeUnit.SECONDS)).isTrue();
              return null;
            })
        .when(mailSender)
        .send(any(SimpleMailMessage.class));
    try (var pool = Executors.newSingleThreadExecutor()) {
      var delivery = pool.submit(dispatcher::dispatchOne);
      try {
        assertThat(entered.await(10, TimeUnit.SECONDS)).isTrue();
        dsl.execute(
            "update auth_mail_outbox set lease_until = now() - interval '1 second' where state = 'CLAIMED'");
      } finally {
        release.countDown();
      }
      assertThat(delivery.get(10, TimeUnit.SECONDS)).isTrue();
    }
    expectInvalidPasswordResetToken(stale.get());
    assertThat(authTokenService.findUser(old, AuthTokenPurpose.PASSWORD_RESET))
        .isEqualTo(user.id());
    reset(mailSender);
    assertThat(dispatcher.dispatchOne()).isTrue();
    String recovered = extractToken(captureOnlyMessage());
    expectInvalidPasswordResetToken(old);
    expectInvalidPasswordResetToken(stale.get());
    resetPasswordViaApi(recovered, NEW_PASSWORD);
  }

  @Test
  void staleAcceptanceCannotOverwriteNewerWorkerCompletion() throws Exception {
    User user = createVerifiedUser("out-of-order@example.com");
    String old = authTokenService.createPasswordResetToken(user.id());
    authService.forgotPassword(new com.offertrack.auth.dto.ForgotPasswordRequest(user.email()));
    var entered = new CountDownLatch(1);
    var release = new CountDownLatch(1);
    var attempts = new java.util.concurrent.atomic.AtomicInteger();
    var stale = new java.util.concurrent.atomic.AtomicReference<String>();
    var newer = new java.util.concurrent.atomic.AtomicReference<String>();
    org.mockito.Mockito.doAnswer(
            invocation -> {
              String token = extractToken(invocation.getArgument(0));
              if (attempts.incrementAndGet() == 1) {
                stale.set(token);
                entered.countDown();
                assertThat(release.await(10, TimeUnit.SECONDS)).isTrue();
              } else {
                newer.set(token);
              }
              return null;
            })
        .when(mailSender)
        .send(any(SimpleMailMessage.class));
    try (var pool = Executors.newSingleThreadExecutor()) {
      var delivery = pool.submit(dispatcher::dispatchOne);
      try {
        assertThat(entered.await(10, TimeUnit.SECONDS)).isTrue();
        dsl.execute(
            "update auth_mail_outbox set lease_until = now() - interval '1 second' where state = 'CLAIMED'");
        assertThat(dispatcher.dispatchOne()).isTrue();
      } finally {
        release.countDown();
      }
      assertThat(delivery.get(10, TimeUnit.SECONDS)).isTrue();
    }
    expectInvalidPasswordResetToken(old);
    expectInvalidPasswordResetToken(stale.get());
    resetPasswordViaApi(newer.get(), NEW_PASSWORD);
    assertThat(countActivePasswordResetTokens(user.id())).isZero();
  }

  @Test
  void failedSecurityNoticeCannotUndoCommittedPasswordChange() throws Exception {
    User user = createVerifiedUser("notice-failure@example.com");
    String token = authTokenService.createPasswordResetToken(user.id());
    resetPasswordViaApi(token, NEW_PASSWORD);
    verifyNoInteractions(mailSender);
    doThrow(new MailSendException("synthetic notice failure"))
        .when(mailSender)
        .send(any(SimpleMailMessage.class));
    assertThat(dispatcher.dispatchOne()).isTrue();
    expectInvalidPasswordResetToken(token);
    assertThat(countActivePasswordResetTokens(user.id())).isZero();
    assertThat(
            passwordService.matches(
                NEW_PASSWORD, userRepository.findById(user.id()).orElseThrow().passwordHash()))
        .isTrue();
  }

  @Test
  void claimedVerificationCannotActivateAfterGoogleClaimsPendingAccount() throws Exception {
    String address = "claim-during-mail@example.com";
    startRegistration(address);
    var entered = new CountDownLatch(1);
    var release = new CountDownLatch(1);
    var candidate = new java.util.concurrent.atomic.AtomicReference<String>();
    org.mockito.Mockito.doAnswer(
            invocation -> {
              candidate.set(extractToken(invocation.getArgument(0)));
              entered.countDown();
              assertThat(release.await(10, TimeUnit.SECONDS)).isTrue();
              return null;
            })
        .when(mailSender)
        .send(any(SimpleMailMessage.class));
    try (var pool = Executors.newSingleThreadExecutor()) {
      var delivery = pool.submit(dispatcher::dispatchOne);
      try {
        assertThat(entered.await(10, TimeUnit.SECONDS)).isTrue();
        authService.loginWithGoogle(
            new GoogleIdentity("claimed-during-delivery", address, null, true, "example.com"));
      } finally {
        release.countDown();
      }
      assertThat(delivery.get(10, TimeUnit.SECONDS)).isTrue();
    }
    expectInvalidToken(candidate.get());
    assertThat(dsl.fetchCount(PENDING_REGISTRATIONS)).isZero();
    var user = userRepository.findByEmail(address).orElseThrow();
    assertThat(user.emailVerifiedAt()).isNotNull();
    assertThat(user.passwordHash()).isNull();
    assertThat(countUnconsumedTokens(user.id())).isZero();
  }

  @Test
  void oldResetWinsWhileSmtpWaitsAndCandidateCannotActivate() throws Exception {
    User user = createVerifiedUser("acceptance-race@example.com");
    String old = authTokenService.createPasswordResetToken(user.id());
    authService.forgotPassword(new com.offertrack.auth.dto.ForgotPasswordRequest(user.email()));
    var entered = new CountDownLatch(1);
    var release = new CountDownLatch(1);
    var candidate = new java.util.concurrent.atomic.AtomicReference<String>();
    org.mockito.Mockito.doAnswer(
            invocation -> {
              candidate.set(extractToken(invocation.getArgument(0)));
              entered.countDown();
              assertThat(release.await(10, TimeUnit.SECONDS)).isTrue();
              return null;
            })
        .when(mailSender)
        .send(any(SimpleMailMessage.class));
    try (var pool = Executors.newSingleThreadExecutor()) {
      var delivery = pool.submit(dispatcher::dispatchOne);
      try {
        assertThat(entered.await(10, TimeUnit.SECONDS)).isTrue();
        expectInvalidPasswordResetToken(candidate.get());
        // The real HTTP request can consume the old link and commit while SMTP waits.
        resetPasswordViaApi(old, NEW_PASSWORD);
      } finally {
        release.countDown();
      }
      assertThat(delivery.get(10, TimeUnit.SECONDS)).isTrue();
    }
    expectInvalidPasswordResetToken(candidate.get());
    assertThat(countActivePasswordResetTokens(user.id())).isZero();
  }

  @Test
  void replacementActivatesOnlyAfterAcceptance() throws Exception {
    User user = createVerifiedUser("replacement-race@example.com");
    String old = authTokenService.createPasswordResetToken(user.id());
    authService.forgotPassword(new com.offertrack.auth.dto.ForgotPasswordRequest(user.email()));
    var entered = new CountDownLatch(1);
    var release = new CountDownLatch(1);
    var candidate = new java.util.concurrent.atomic.AtomicReference<String>();
    org.mockito.Mockito.doAnswer(
            invocation -> {
              candidate.set(extractToken(invocation.getArgument(0)));
              entered.countDown();
              assertThat(release.await(10, TimeUnit.SECONDS)).isTrue();
              return null;
            })
        .when(mailSender)
        .send(any(SimpleMailMessage.class));
    try (var pool = Executors.newSingleThreadExecutor()) {
      var delivery = pool.submit(dispatcher::dispatchOne);
      try {
        assertThat(entered.await(10, TimeUnit.SECONDS)).isTrue();
        expectInvalidPasswordResetToken(candidate.get());
        assertThat(authTokenService.findUser(old, AuthTokenPurpose.PASSWORD_RESET))
            .isEqualTo(user.id());
        assertThat(dispatcher.dispatchOne()).isFalse();
      } finally {
        release.countDown();
      }
      assertThat(delivery.get(10, TimeUnit.SECONDS)).isTrue();
    }
    expectInvalidPasswordResetToken(old);
    resetPasswordViaApi(candidate.get(), NEW_PASSWORD);
    assertThat(countActivePasswordResetTokens(user.id())).isZero();
  }

  @Test
  void smtpAuthenticationTemporaryFailureRetriesAndPermanentFailurePreservesActiveLink()
      throws Exception {
    User user = createVerifiedUser("smtp-auth-retry@example.com");
    String old = authTokenService.createPasswordResetToken(user.id());
    authService.forgotPassword(new com.offertrack.auth.dto.ForgotPasswordRequest(user.email()));
    doThrow(
            new org.springframework.mail.MailAuthenticationException(
                new jakarta.mail.AuthenticationFailedException("454 synthetic transient reply")))
        .when(mailSender)
        .send(any(SimpleMailMessage.class));
    assertThat(dispatcher.dispatchOne()).isTrue();
    var intent = dsl.selectFrom(AUTH_MAIL_OUTBOX).fetchSingle();
    assertThat(intent.getState()).isEqualTo("PENDING");
    assertThat(intent.getAttempts()).isEqualTo(1);
    assertThat(intent.getDueAt()).isAfter(intent.getCreatedAt());
    String failedCandidate = extractToken(captureOnlyMessage());
    expectInvalidPasswordResetToken(failedCandidate);
    assertThat(authTokenService.findUser(old, AuthTokenPurpose.PASSWORD_RESET))
        .isEqualTo(user.id());
    dsl.update(AUTH_MAIL_OUTBOX)
        .set(AUTH_MAIL_OUTBOX.DUE_AT, OffsetDateTime.now().minusSeconds(1))
        .where(AUTH_MAIL_OUTBOX.ID.eq(intent.getId()))
        .execute();
    reset(mailSender);
    assertThat(dispatcher.dispatchOne()).isTrue();
    String active = extractToken(captureOnlyMessage());
    assertThat(active.equals(failedCandidate)).isFalse();
    expectInvalidPasswordResetToken(old);
    assertThat(authTokenService.findUser(active, AuthTokenPurpose.PASSWORD_RESET))
        .isEqualTo(user.id());

    authService.forgotPassword(new com.offertrack.auth.dto.ForgotPasswordRequest(user.email()));
    reset(mailSender);
    doThrow(
            new org.springframework.mail.MailAuthenticationException(
                new jakarta.mail.AuthenticationFailedException("535 synthetic permanent reply")))
        .when(mailSender)
        .send(any(SimpleMailMessage.class));
    assertThat(dispatcher.dispatchOne()).isTrue();
    assertThat(dsl.fetchCount(AUTH_MAIL_OUTBOX, AUTH_MAIL_OUTBOX.STATE.eq("FAILED"))).isEqualTo(1);
    assertThat(dispatcher.dispatchOne()).isFalse();
    expectInvalidPasswordResetToken(extractToken(captureOnlyMessage()));
    assertThat(authTokenService.findUser(active, AuthTokenPurpose.PASSWORD_RESET))
        .isEqualTo(user.id());
  }

  @org.junit.jupiter.params.ParameterizedTest
  @org.junit.jupiter.params.provider.ValueSource(booleans = {false, true})
  void twoPasswordChangesRetainIndependentNotices(boolean claimFirst) throws Exception {
    User user = createVerifiedUser("notice-independent@example.com");
    resetPasswordViaApi(authTokenService.createPasswordResetToken(user.id()), NEW_PASSWORD);
    var first = dsl.selectFrom(AUTH_MAIL_OUTBOX).fetchSingle();
    // Make the first event's original deadline distinct without sleeping or changing its validity.
    dsl.update(AUTH_MAIL_OUTBOX)
        .set(AUTH_MAIL_OUTBOX.EXPIRES_AT, first.getExpiresAt().minusMinutes(1))
        .where(AUTH_MAIL_OUTBOX.ID.eq(first.getId()))
        .execute();
    var entered = new CountDownLatch(1);
    var release = new CountDownLatch(1);
    if (claimFirst) {
      org.mockito.Mockito.doAnswer(
              invocation -> {
                entered.countDown();
                assertThat(release.await(10, TimeUnit.SECONDS)).isTrue();
                return null;
              })
          .when(mailSender)
          .send(any(SimpleMailMessage.class));
    }
    try (var pool = Executors.newSingleThreadExecutor()) {
      Future<Boolean> delivery = claimFirst ? pool.submit(dispatcher::dispatchOne) : null;
      try {
        if (claimFirst) assertThat(entered.await(10, TimeUnit.SECONDS)).isTrue();
        resetPasswordViaApi(authTokenService.createPasswordResetToken(user.id()), PASSWORD);
        var notices =
            dsl.selectFrom(AUTH_MAIL_OUTBOX).orderBy(AUTH_MAIL_OUTBOX.ENQUEUE_ORDER).fetch();
        assertThat(notices).hasSize(2);
        assertThat(notices.get(0).getId()).isEqualTo(first.getId());
        assertThat(notices.get(0).getState()).isEqualTo(claimFirst ? "CLAIMED" : "PENDING");
        assertThat(notices.get(1).getState()).isEqualTo("PENDING");
        assertThat(notices.get(1).getAttempts()).isZero();
        assertThat(notices.get(1).getExpiresAt()).isAfter(notices.get(0).getExpiresAt());
        if (claimFirst) assertThat(dispatcher.dispatchOne()).isFalse();
      } finally {
        release.countDown();
      }
      if (claimFirst) assertThat(delivery.get(10, TimeUnit.SECONDS)).isTrue();
      else assertThat(dispatcher.dispatchOne()).isTrue();
    }
    assertThat(dsl.fetchCount(AUTH_MAIL_OUTBOX, AUTH_MAIL_OUTBOX.STATE.eq("COMPLETE")))
        .isEqualTo(1);
    assertThat(dsl.fetchCount(AUTH_MAIL_OUTBOX, AUTH_MAIL_OUTBOX.STATE.eq("PENDING"))).isEqualTo(1);
    assertThat(dispatcher.dispatchOne()).isTrue();
    assertThat(dsl.fetchCount(AUTH_MAIL_OUTBOX, AUTH_MAIL_OUTBOX.STATE.eq("COMPLETE")))
        .isEqualTo(2);
    assertThat(dispatcher.dispatchOne()).isFalse();
    var messages = ArgumentCaptor.forClass(SimpleMailMessage.class);
    verify(mailSender, times(2)).send(messages.capture());
    for (var message : messages.getAllValues()) {
      assertThat(message.getSubject()).isEqualTo("Your OfferTrack password changed");
      assertThat(message.getText()).doesNotContain("token=", PASSWORD, NEW_PASSWORD);
    }
  }

  @Test
  void forgotPasswordReturnsOkWhenEmailSendingFails() throws Exception {
    User user = createVerifiedUser("forgot-send-failure@example.com");
    authTokenService.createPasswordResetToken(user.id());
    doThrow(new MailSendException("boom")).when(mailSender).send(any(SimpleMailMessage.class));

    mockMvc
        .perform(
            post("/auth/password/forgot")
                .with(csrf())
                .contentType(MediaType.APPLICATION_JSON)
                .content(emailJson("forgot-send-failure@example.com")))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.ok").value(true));

    assertThat(countPasswordResetTokens(user.id())).isEqualTo(1);
    verifyNoInteractions(mailSender);
    assertThat(dispatcher.dispatchOne()).isTrue();
    assertThat(countPasswordResetTokens(user.id())).isEqualTo(1);
    assertThat(countActivePasswordResetTokens(user.id())).isEqualTo(1);
    verify(mailSender).send(any(SimpleMailMessage.class));
  }

  @Test
  void resetPasswordRejectsInvalidExpiredConsumedAndWrongPurposeTokens() throws Exception {
    expectInvalidPasswordResetToken("not-a-valid-token");

    User expiredUser = createVerifiedUser("reset-expired@example.com");
    String expiredToken = authTokenService.createPasswordResetToken(expiredUser.id());
    dsl.update(USER_AUTH_TOKENS)
        .set(USER_AUTH_TOKENS.EXPIRES_AT, OffsetDateTime.now().minusMinutes(1))
        .where(USER_AUTH_TOKENS.USER_ID.eq(expiredUser.id()))
        .and(USER_AUTH_TOKENS.PURPOSE.eq(AuthTokenPurpose.PASSWORD_RESET.value()))
        .execute();
    expectInvalidPasswordResetToken(expiredToken);

    User consumedUser = createVerifiedUser("reset-consumed@example.com");
    String consumedToken = authTokenService.createPasswordResetToken(consumedUser.id());
    resetPasswordViaApi(consumedToken, NEW_PASSWORD);
    expectInvalidPasswordResetToken(consumedToken);

    User wrongPurposeUser = createUnverifiedUser("reset-wrong-purpose@example.com");
    String emailVerificationToken =
        authTokenService.createEmailVerificationToken(wrongPurposeUser.id());
    expectInvalidPasswordResetToken(emailVerificationToken);
  }

  @Test
  void resetPasswordUpdatesHashConsumesTokensAndAllowsNewPasswordLogin() throws Exception {
    User user = createVerifiedUser("reset-success@example.com");
    String token = authTokenService.createPasswordResetToken(user.id());
    insertActivePasswordResetToken(user.id());

    resetPasswordViaApi(token, NEW_PASSWORD);

    User updatedUser = userRepository.findByEmail("reset-success@example.com").orElseThrow();
    assertThat(passwordService.matches(PASSWORD, updatedUser.passwordHash())).isFalse();
    assertThat(passwordService.matches(NEW_PASSWORD, updatedUser.passwordHash())).isTrue();
    assertThat(countActivePasswordResetTokens(user.id())).isZero();

    mockMvc
        .perform(
            post("/auth/login")
                .with(csrf())
                .contentType(MediaType.APPLICATION_JSON)
                .content(credentialsJson("reset-success@example.com", PASSWORD)))
        .andExpect(status().isUnauthorized());

    mockMvc
        .perform(
            post("/auth/login")
                .with(csrf())
                .contentType(MediaType.APPLICATION_JSON)
                .content(credentialsJson("reset-success@example.com", NEW_PASSWORD)))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.user.email").value("reset-success@example.com"))
        .andExpect(cookie().exists(CookieService.ACCESS_TOKEN_COOKIE_NAME));
  }

  @Test
  void resetPasswordRejectsOutstandingTokenForLegacyPasswordlessUser() throws Exception {
    User user =
        userRepository
            .insertVerifiedOAuthUserIfAbsent(
                "reset-null-hash@example.com", "Legacy", OffsetDateTime.now())
            .orElseThrow();
    String token = authTokenService.createPasswordResetToken(user.id());

    expectInvalidPasswordResetToken(token);

    assertThat(userRepository.findById(user.id()).orElseThrow().equals(user))
        .as("legacy user row is unchanged")
        .isTrue();
    assertThat(countPasswordResetTokens(user.id())).isEqualTo(1);
    assertThat(countActivePasswordResetTokens(user.id())).isEqualTo(1);
    verifyNoInteractions(mailSender);
  }

  @Test
  void resetPasswordRejectsLegacyPendingUserWithPasswordHash() throws Exception {
    User user = createUnverifiedUser("reset-unverified@example.com");
    String token = authTokenService.createPasswordResetToken(user.id());

    expectInvalidPasswordResetToken(token);

    User updatedUser = userRepository.findByEmail("reset-unverified@example.com").orElseThrow();
    assertThat(updatedUser.equals(user)).isTrue();
    assertThat(countActivePasswordResetTokens(user.id())).isEqualTo(1);
  }

  @Test
  void verifiedUserCanLogin() throws Exception {
    User user = createUnverifiedUser("verified@example.com");
    userRepository.markEmailVerified(user.id(), OffsetDateTime.now());

    mockMvc
        .perform(
            post("/auth/login")
                .with(csrf())
                .contentType(MediaType.APPLICATION_JSON)
                .content(credentialsJson("verified@example.com")))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.user.email").value("verified@example.com"))
        .andExpect(cookie().exists(CookieService.ACCESS_TOKEN_COOKIE_NAME));
  }

  private void expectInvalidToken(String token) throws Exception {
    mockMvc
        .perform(verificationRequest(token, PASSWORD).with(csrf()))
        .andExpect(status().isBadRequest())
        .andExpect(jsonPath("$.code").value("INVALID_AUTH_TOKEN"));
  }

  private void expectInvalidPasswordResetToken(String token) throws Exception {
    mockMvc
        .perform(
            post("/auth/password/reset")
                .with(csrf())
                .contentType(MediaType.APPLICATION_JSON)
                .content(passwordResetJson(token, NEW_PASSWORD)))
        .andExpect(status().isBadRequest())
        .andExpect(jsonPath("$.code").value("INVALID_AUTH_TOKEN"));
  }

  private void resetPasswordViaApi(String token, String newPassword) throws Exception {
    mockMvc
        .perform(
            post("/auth/password/reset")
                .with(csrf())
                .contentType(MediaType.APPLICATION_JSON)
                .content(passwordResetJson(token, newPassword)))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.ok").value(true));
  }

  private RegistrationResult registerViaApi(String email) throws Exception {
    startRegistration(email);
    User user = userRepository.findByEmail(email).orElseThrow();
    return new RegistrationResult(user.id(), extractToken(captureOnlyMessage()));
  }

  private Cookie startRegistration(String email) throws Exception {
    return startRegistration(email, PASSWORD);
  }

  private Cookie startRegistration(String email, String password) throws Exception {
    return mockMvc
        .perform(registrationRequest(credentialsJson(email, password)))
        .andExpect(status().isOk())
        .andExpect(content().string("{\"emailVerificationRequired\":true}"))
        .andExpect(cookie().doesNotExist(CookieService.ACCESS_TOKEN_COOKIE_NAME))
        .andExpect(cookie().doesNotExist(CookieService.REFRESH_TOKEN_COOKIE_NAME))
        .andExpect(cookie().httpOnly("registration", true))
        .andExpect(cookie().maxAge("registration", 1800))
        .andReturn()
        .getResponse()
        .getCookie("registration");
  }

  private static MockHttpServletRequestBuilder registrationRequest(String body) {
    return post("/auth/register")
        .with(csrf())
        .contentType(MediaType.APPLICATION_JSON)
        .content(body);
  }

  private org.springframework.test.web.servlet.ResultActions resendVerification(
      String email, Cookie... proof) throws Exception {
    var request =
        post("/auth/email/verification/resend")
            .with(csrf())
            .contentType(MediaType.APPLICATION_JSON)
            .content(emailJson(email));
    if (proof.length > 0) request.cookie(proof);
    return mockMvc.perform(request);
  }

  private static MockHttpServletRequestBuilder verificationRequest(String token, String password) {
    return post("/auth/email/verify")
        .contentType(MediaType.APPLICATION_JSON)
        .content(passwordResetJson(token, password));
  }

  private void completeViaApi(String token) throws Exception {
    mockMvc
        .perform(verificationRequest(token, PASSWORD).with(csrf()))
        .andExpect(status().isOk())
        .andExpect(content().string("{\"verified\":true}"))
        .andExpect(header().doesNotExist(HttpHeaders.SET_COOKIE));
  }

  private SimpleMailMessage captureOnlyMessage() {
    while (dispatcher.dispatchOne()) {}
    ArgumentCaptor<SimpleMailMessage> messageCaptor =
        ArgumentCaptor.forClass(SimpleMailMessage.class);
    verify(mailSender).send(messageCaptor.capture());
    return messageCaptor.getValue();
  }

  private List<SimpleMailMessage> captureMessages(int count) {
    while (dispatcher.dispatchOne()) {}
    ArgumentCaptor<SimpleMailMessage> messageCaptor =
        ArgumentCaptor.forClass(SimpleMailMessage.class);
    verify(mailSender, times(count)).send(messageCaptor.capture());
    return messageCaptor.getAllValues();
  }

  private String extractToken(SimpleMailMessage message) {
    var matcher = EMAIL_TOKEN_PATTERN.matcher(message.getText());
    assertThat(matcher.find()).isTrue();
    return matcher.group(1);
  }

  private User createUnverifiedUser(String email) {
    return userRepository.createUser(email, passwordService.hash(PASSWORD), "Test User");
  }

  private User createVerifiedUser(String email) {
    User user = createUnverifiedUser(email);
    userRepository.markEmailVerified(user.id(), OffsetDateTime.now());
    return user;
  }

  private void setPasswordHash(UUID userId, String passwordHash) {
    dsl.update(USERS).set(USERS.PASSWORD_HASH, passwordHash).where(USERS.ID.eq(userId)).execute();
  }

  private int countPasswordResetTokens(UUID userId) {
    return dsl.fetchCount(
        USER_AUTH_TOKENS,
        USER_AUTH_TOKENS.USER_ID.eq(userId),
        USER_AUTH_TOKENS.PURPOSE.eq(AuthTokenPurpose.PASSWORD_RESET.value()));
  }

  private int countUnconsumedTokens(UUID userId) {
    return dsl.fetchCount(
        USER_AUTH_TOKENS,
        USER_AUTH_TOKENS.USER_ID.eq(userId),
        USER_AUTH_TOKENS.CONSUMED_AT.isNull());
  }

  private int countActivePasswordResetTokens(UUID userId) {
    return dsl.fetchCount(
        USER_AUTH_TOKENS,
        USER_AUTH_TOKENS.USER_ID.eq(userId),
        USER_AUTH_TOKENS.PURPOSE.eq(AuthTokenPurpose.PASSWORD_RESET.value()),
        USER_AUTH_TOKENS.CONSUMED_AT.isNull());
  }

  private void insertActivePasswordResetToken(UUID userId) {
    OffsetDateTime now = OffsetDateTime.now();

    dsl.insertInto(USER_AUTH_TOKENS)
        .set(USER_AUTH_TOKENS.ID, UUID.randomUUID())
        .set(USER_AUTH_TOKENS.USER_ID, userId)
        .set(USER_AUTH_TOKENS.PURPOSE, AuthTokenPurpose.PASSWORD_RESET.value())
        .set(USER_AUTH_TOKENS.TOKEN_HASH, "a".repeat(64))
        .set(USER_AUTH_TOKENS.EXPIRES_AT, now.plusHours(1))
        .set(USER_AUTH_TOKENS.CREATED_AT, now)
        .execute();
  }

  private static String credentialsJson(String email) {
    return credentialsJson(email, PASSWORD);
  }

  private static String credentialsJson(String email, String password) {
    return """
        {
          "email": "%s",
          "password": "%s"
        }
        """
        .formatted(email, password);
  }

  private static String emailJson(String email) {
    return """
        {
          "email": "%s"
        }
        """
        .formatted(email);
  }

  private static String passwordResetJson(String token, String newPassword) {
    return """
        {
          "token": "%s",
          "newPassword": "%s"
        }
        """
        .formatted(token, newPassword);
  }

  private record RegistrationResult(UUID userId, String token) {}
}
