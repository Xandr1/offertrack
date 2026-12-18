package com.offertrack.applications;

import static org.assertj.core.api.Assertions.assertThat;
import static org.hamcrest.Matchers.hasItem;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.inOrder;
import static org.mockito.Mockito.verifyNoInteractions;
import static org.mockito.Mockito.when;
import static org.springframework.security.test.web.servlet.request.SecurityMockMvcRequestPostProcessors.csrf;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.header;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.offertrack.applications.dto.ApplicationDraftInterviewResponse;
import com.offertrack.applications.dto.ApplicationDraftResponse;
import com.offertrack.auth.AuthService;
import com.offertrack.auth.CookieService;
import com.offertrack.auth.JwtAuthenticationFilter;
import com.offertrack.auth.JwtService;
import com.offertrack.config.RequestIdFilter;
import com.offertrack.config.SecurityConfig;
import com.offertrack.interviews.InterviewStatus;
import com.offertrack.interviews.InterviewType;
import com.offertrack.ratelimit.RateLimitExceededException;
import com.offertrack.ratelimit.RateLimitGuard;
import com.offertrack.ratelimit.RateLimitPolicy;
import com.offertrack.ratelimit.RateLimitSubjectType;
import jakarta.servlet.http.Cookie;
import java.util.List;
import java.util.UUID;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.mockito.InOrder;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.system.CapturedOutput;
import org.springframework.boot.test.system.OutputCaptureExtension;
import org.springframework.boot.webmvc.test.autoconfigure.WebMvcTest;
import org.springframework.context.annotation.Import;
import org.springframework.http.MediaType;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.util.StringUtils;

@WebMvcTest(
    controllers = ApplicationDraftController.class,
    properties = {"debug=false", "logging.level.org.springframework.web=INFO"})
@Import({SecurityConfig.class, JwtAuthenticationFilter.class, RequestIdFilter.class})
@ExtendWith(OutputCaptureExtension.class)
class ApplicationDraftControllerSecurityTest {
  private static final String TEST_TOKEN = "test-token";
  private static final UUID AUTHENTICATED_USER_ID =
      UUID.fromString("11111111-1111-1111-1111-111111111111");
  private static final String AUTHENTICATED_USER_EMAIL = "user@example.com";

  @Autowired private MockMvc mockMvc;

  @MockitoBean private ApplicationDraftService applicationDraftService;
  @MockitoBean private AuthService authService;
  @MockitoBean private CookieService cookieService;
  @MockitoBean private JwtService jwtService;
  @MockitoBean private com.offertrack.auth.AuthSessionService sessions;
  @MockitoBean private com.offertrack.auth.AuthSessionCleanup cleanup;
  @MockitoBean private com.offertrack.auth.AuthTokenCleanup tokenCleanup;
  @MockitoBean private RateLimitGuard rateLimitGuard;

  @BeforeEach
  void setUpAuthentication() {
    when(jwtService.verify(TEST_TOKEN))
        .thenReturn(
            java.util.Optional.of(
                new JwtService.AccessClaims(
                    AUTHENTICATED_USER_ID,
                    UUID.fromString("22222222-2222-2222-2222-222222222222"),
                    java.time.Instant.now(),
                    java.time.Instant.now().plusSeconds(900))));
    when(sessions.authenticates(org.mockito.ArgumentMatchers.any())).thenReturn(true);
  }

  @Test
  void postDraftReturnsUnauthorizedWhenUnauthenticated() throws Exception {
    mockMvc
        .perform(
            post("/api/applications/draft")
                .contentType(MediaType.APPLICATION_JSON_VALUE)
                .content("{\"jobUrl\":\"https://example.com/jobs/123\"}"))
        .andExpect(status().isUnauthorized());

    verifyNoInteractions(applicationDraftService, rateLimitGuard);
  }

  @Test
  void postDraftReturnsDraftForAuthenticatedUser() throws Exception {
    when(applicationDraftService.createDraft(any())).thenReturn(sampleDraftResponse());

    mockMvc
        .perform(
            post("/api/applications/draft")
                .with(csrf())
                .header("X-Expected-User-Id", AUTHENTICATED_USER_ID.toString())
                .cookie(accessTokenCookie())
                .contentType(MediaType.APPLICATION_JSON_VALUE)
                .content("{\"jobUrl\":\"example.com/jobs/123\"}"))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.companyName").value("Acme"))
        .andExpect(jsonPath("$.positionTitle").value("Backend Engineer"))
        .andExpect(jsonPath("$.jobUrl").value("https://example.com/jobs/123"))
        .andExpect(jsonPath("$.stage").value("initial"))
        .andExpect(jsonPath("$.interviews[0].type").value("technical"))
        .andExpect(jsonPath("$.interviews[0].status").value("initial"))
        .andExpect(jsonPath("$.interviews[0].scheduledAt").doesNotExist())
        .andExpect(jsonPath("$.warnings[0]").value("Location was not explicit."));

    InOrder quotaBeforeAi = inOrder(rateLimitGuard, applicationDraftService);
    quotaBeforeAi.verify(rateLimitGuard).checkAiDraft(AUTHENTICATED_USER_ID);
    quotaBeforeAi.verify(applicationDraftService).createDraft(any());
  }

  @Test
  void postDraftReturnsBadRequestForInvalidUrl() throws Exception {
    mockMvc
        .perform(
            post("/api/applications/draft")
                .with(csrf())
                .header("X-Expected-User-Id", AUTHENTICATED_USER_ID.toString())
                .cookie(accessTokenCookie())
                .contentType(MediaType.APPLICATION_JSON_VALUE)
                .content("{\"jobUrl\":\"ftp://example.com/jobs/123\"}"))
        .andExpect(status().isBadRequest())
        .andExpect(jsonPath("$.status").value(400))
        .andExpect(jsonPath("$.code").value("VALIDATION_ERROR"))
        .andExpect(jsonPath("$.fieldErrors[*].field", hasItem("jobUrl")))
        .andExpect(jsonPath("$.path").value("/api/applications/draft"));

    verifyNoInteractions(applicationDraftService, rateLimitGuard);
  }

  @Test
  void postDraftMapsAiServiceUnavailableToBadGateway() throws Exception {
    when(applicationDraftService.createDraft(any())).thenThrow(new AiServiceUnavailableException());

    mockMvc
        .perform(
            post("/api/applications/draft")
                .with(csrf())
                .header("X-Expected-User-Id", AUTHENTICATED_USER_ID.toString())
                .cookie(accessTokenCookie())
                .contentType(MediaType.APPLICATION_JSON_VALUE)
                .content("{\"jobUrl\":\"https://example.com/jobs/123\"}"))
        .andExpect(status().isBadGateway())
        .andExpect(jsonPath("$.status").value(502))
        .andExpect(jsonPath("$.code").value("AI_SERVICE_UNAVAILABLE"))
        .andExpect(jsonPath("$.message").value("AI service is unavailable."));
  }

  @Test
  void postDraftMapsAiServiceTimeoutToGatewayTimeout() throws Exception {
    when(applicationDraftService.createDraft(any())).thenThrow(new AiServiceTimeoutException());

    mockMvc
        .perform(
            post("/api/applications/draft")
                .with(csrf())
                .header("X-Expected-User-Id", AUTHENTICATED_USER_ID.toString())
                .cookie(accessTokenCookie())
                .contentType(MediaType.APPLICATION_JSON_VALUE)
                .content("{\"jobUrl\":\"https://example.com/jobs/123\"}"))
        .andExpect(status().isGatewayTimeout())
        .andExpect(jsonPath("$.status").value(504))
        .andExpect(jsonPath("$.code").value("AI_SERVICE_TIMEOUT"))
        .andExpect(jsonPath("$.message").value("AI service timed out."));
  }

  @Test
  void postDraftMapsAiServiceFetchFailedToBadGateway() throws Exception {
    when(applicationDraftService.createDraft(any())).thenThrow(new AiServiceFetchFailedException());

    mockMvc
        .perform(
            post("/api/applications/draft")
                .with(csrf())
                .header("X-Expected-User-Id", AUTHENTICATED_USER_ID.toString())
                .cookie(accessTokenCookie())
                .contentType(MediaType.APPLICATION_JSON_VALUE)
                .content("{\"jobUrl\":\"https://example.com/jobs/123\"}"))
        .andExpect(status().isBadGateway())
        .andExpect(jsonPath("$.status").value(502))
        .andExpect(jsonPath("$.code").value("AI_SERVICE_FETCH_FAILED"))
        .andExpect(jsonPath("$.message").value("AI service could not fetch the job URL."));
  }

  @Test
  void postDraftReturnsOneSafelyCorrelatedRateLimitResponseBeforeCallingAiService(
      CapturedOutput output) throws Exception {
    org.mockito.Mockito.doThrow(
            new RateLimitExceededException(
                List.of(RateLimitPolicy.AI_USER_MINUTE, RateLimitPolicy.AI_USER_DAY),
                List.of(RateLimitSubjectType.USER),
                42))
        .when(rateLimitGuard)
        .checkAiDraft(AUTHENTICATED_USER_ID);

    mockMvc
        .perform(
            post("/api/applications/draft")
                .with(csrf())
                .header("X-Expected-User-Id", AUTHENTICATED_USER_ID.toString())
                .cookie(accessTokenCookie())
                .header("X-Request-Id", "draft-correlation-id")
                .contentType(MediaType.APPLICATION_JSON_VALUE)
                .content("{\"jobUrl\":\"https://example.com/jobs/123\"}"))
        .andExpect(status().isTooManyRequests())
        .andExpect(header().string("Retry-After", "42"))
        .andExpect(header().string("X-Request-Id", "draft-correlation-id"))
        .andExpect(jsonPath("$.code").value("RATE_LIMITED"));

    verifyNoInteractions(applicationDraftService);
    assertThat(output.getOut())
        .contains(
            "rate_limit_denied method=POST route=/api/applications/draft status=429",
            "error_code=RATE_LIMITED",
            "denied_policies=[ai-user-minute, ai-user-day]",
            "subject_types=[user]",
            "retry_after=42",
            "request_id=draft-correlation-id")
        .doesNotContain(
            AUTHENTICATED_USER_ID.toString(),
            AUTHENTICATED_USER_EMAIL,
            TEST_TOKEN,
            "https://example.com/jobs/123");
    assertThat(StringUtils.countOccurrencesOf(output.getOut(), "rate_limit_denied")).isEqualTo(1);
  }

  private static Cookie accessTokenCookie() {
    return new Cookie(CookieService.ACCESS_TOKEN_COOKIE_NAME, TEST_TOKEN);
  }

  private static ApplicationDraftResponse sampleDraftResponse() {
    return new ApplicationDraftResponse(
        "Acme",
        "Backend Engineer",
        "https://example.com/jobs/123",
        null,
        "remote",
        ApplicationStage.INITIAL,
        "Acme is hiring a backend engineer for API and platform work. The role is remote.",
        List.of(
            new ApplicationDraftInterviewResponse(
                InterviewType.TECHNICAL, InterviewStatus.INITIAL, null)),
        List.of("Location was not explicit."));
  }
}
