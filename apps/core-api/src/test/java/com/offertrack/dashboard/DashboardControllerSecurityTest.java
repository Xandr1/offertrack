package com.offertrack.dashboard;

import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.offertrack.applications.ApplicationStage;
import com.offertrack.auth.AuthService;
import com.offertrack.auth.CookieService;
import com.offertrack.auth.JwtAuthenticationFilter;
import com.offertrack.auth.JwtService;
import com.offertrack.config.SecurityConfig;
import com.offertrack.dashboard.dto.DashboardApplicationItemResponse;
import com.offertrack.dashboard.dto.DashboardInterviewItemResponse;
import com.offertrack.dashboard.dto.DashboardModulePageResponse;
import com.offertrack.dashboard.dto.DashboardSummaryResponse;
import com.offertrack.interviews.InterviewStatus;
import com.offertrack.interviews.InterviewType;
import jakarta.servlet.http.Cookie;
import java.time.OffsetDateTime;
import java.util.List;
import java.util.UUID;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.webmvc.test.autoconfigure.WebMvcTest;
import org.springframework.context.annotation.Import;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.test.web.servlet.MockMvc;

@WebMvcTest(controllers = DashboardController.class)
@Import({SecurityConfig.class, JwtAuthenticationFilter.class})
class DashboardControllerSecurityTest {
  private static final String TEST_TOKEN = "test-token";
  private static final UUID AUTHENTICATED_USER_ID =
      UUID.fromString("11111111-1111-1111-1111-111111111111");
  private static final String AUTHENTICATED_USER_EMAIL = "user@example.com";

  @Autowired private MockMvc mockMvc;

  @MockitoBean private DashboardService dashboardService;
  @MockitoBean private AuthService authService;
  @MockitoBean private CookieService cookieService;
  @MockitoBean private JwtService jwtService;
  @MockitoBean private com.offertrack.auth.AuthSessionService sessions;
  @MockitoBean private com.offertrack.auth.AuthSessionCleanup cleanup;
  @MockitoBean private com.offertrack.auth.AuthTokenCleanup tokenCleanup;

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
  void getSummaryReturnsUnauthorizedWhenUnauthenticated() throws Exception {
    mockMvc.perform(get("/api/dashboard/summary")).andExpect(status().isUnauthorized());
  }

  @Test
  void getSummaryReturnsOkForAuthenticatedUser() throws Exception {
    UUID applicationId = UUID.randomUUID();
    UUID interviewId = UUID.randomUUID();
    DashboardSummaryResponse response =
        new DashboardSummaryResponse(
            8,
            3,
            2,
            1,
            4,
            8,
            9,
            3,
            new DashboardModulePageResponse<>(
                1,
                List.of(
                    new DashboardApplicationItemResponse(
                        applicationId,
                        "Acme",
                        "Backend Engineer",
                        ApplicationStage.APPLIED,
                        null,
                        "Remote",
                        "remote",
                        OffsetDateTime.parse("2026-05-01T10:15:00Z"),
                        OffsetDateTime.parse("2026-04-30T10:15:00Z"),
                        OffsetDateTime.parse("2026-05-01T10:15:00Z"))),
                1,
                false),
            new DashboardModulePageResponse<>(
                1,
                List.of(
                    new DashboardInterviewItemResponse(
                        applicationId,
                        interviewId,
                        "Acme",
                        "Backend Engineer",
                        null,
                        null,
                        null,
                        OffsetDateTime.parse("2026-06-08T09:00:00Z"),
                        InterviewType.TECHNICAL,
                        InterviewStatus.SCHEDULED)),
                1,
                false),
            new DashboardModulePageResponse<>(0, List.of(), 0, false));

    when(dashboardService.getSummary(eq(AUTHENTICATED_USER_ID))).thenReturn(response);

    mockMvc
        .perform(
            get("/api/dashboard/summary")
                .cookie(accessTokenCookie())
                .header("X-Expected-User-Id", AUTHENTICATED_USER_ID.toString()))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.activeProcesses").value(8))
        .andExpect(jsonPath("$.needsAttention").value(3))
        .andExpect(jsonPath("$.interviewing").value(2))
        .andExpect(jsonPath("$.offers").value(1))
        .andExpect(jsonPath("$.rejected").value(4))
        .andExpect(jsonPath("$.followUpAfterApplyingDays").value(8))
        .andExpect(jsonPath("$.upcomingInterviewDays").value(9))
        .andExpect(jsonPath("$.followUpAfterInterviewDays").value(3))
        .andExpect(jsonPath("$.applicationsToFollowUp.totalCount").value(1))
        .andExpect(
            jsonPath("$.applicationsToFollowUp.items[0].applicationId")
                .value(applicationId.toString()))
        .andExpect(
            jsonPath("$.applicationsToFollowUp.items[0].createdAt").value("2026-04-30T10:15:00Z"))
        .andExpect(
            jsonPath("$.upcomingInterviews.items[0].interviewId").value(interviewId.toString()))
        .andExpect(jsonPath("$.upcomingInterviews.items[0].status").value("scheduled"));

    verify(dashboardService).getSummary(AUTHENTICATED_USER_ID);
  }

  private static Cookie accessTokenCookie() {
    return new Cookie(CookieService.ACCESS_TOKEN_COOKIE_NAME, TEST_TOKEN);
  }
}
