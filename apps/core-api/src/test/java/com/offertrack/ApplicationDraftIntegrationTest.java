package com.offertrack;

import static com.offertrack.jooq.generated.tables.ApplicationInterviews.APPLICATION_INTERVIEWS;
import static com.offertrack.jooq.generated.tables.JobApplications.JOB_APPLICATIONS;
import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.verifyNoInteractions;
import static org.mockito.Mockito.when;
import static org.springframework.security.test.web.servlet.request.SecurityMockMvcRequestPostProcessors.csrf;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.offertrack.applications.AiServiceClient;
import com.offertrack.applications.ApplicationStage;
import com.offertrack.applications.dto.ApplicationDraftResponse;
import com.offertrack.auth.CookieService;
import com.offertrack.ratelimit.RateLimitGuard;
import java.util.List;
import org.jooq.DSLContext;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.boot.webmvc.test.autoconfigure.MockMvcPrint;
import org.springframework.context.annotation.Import;
import org.springframework.http.MediaType;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.test.web.servlet.MockMvc;

@SpringBootTest(properties = "management.health.mail.enabled=false")
@AutoConfigureMockMvc(print = MockMvcPrint.NONE)
@Import(TestcontainersConfiguration.class)
class ApplicationDraftIntegrationTest {
  private static final String AUTHENTICATED_USER_EMAIL = "user@example.com";

  @Autowired private MockMvc mockMvc;
  @Autowired private com.offertrack.auth.AuthService authService;
  @Autowired private DSLContext dsl;

  @MockitoBean private AiServiceClient aiServiceClient;

  @org.springframework.test.context.bean.override.mockito.MockitoSpyBean
  private RateLimitGuard rateLimitGuard;

  @BeforeEach
  void cleanDatabase() {
    dsl.execute("delete from application_interviews");
    dsl.execute("delete from job_applications");
    dsl.execute("delete from users");
  }

  @Test
  void authenticatedDraftRequestCallsAiServiceAndDoesNotCreateRecords() throws Exception {
    when(aiServiceClient.parseJob(any()))
        .thenReturn(
            new ApplicationDraftResponse(
                "Acme",
                "Backend Engineer",
                "https://example.com/jobs/123",
                "Remote",
                "remote",
                ApplicationStage.INITIAL,
                "Acme is hiring a backend engineer for API and platform work. The role is remote.",
                List.of(),
                List.of()));

    var login =
        authService.loginWithGoogle(
            new com.offertrack.auth.GoogleIdentity(
                "draft-subject", AUTHENTICATED_USER_EMAIL, "User", true, "example.com"));
    mockMvc
        .perform(
            post("/api/applications/draft")
                .with(csrf())
                .cookie(
                    new jakarta.servlet.http.Cookie(
                        CookieService.ACCESS_TOKEN_COOKIE_NAME, login.accessToken()))
                .header("X-Expected-User-Id", login.response().user().id().toString())
                .contentType(MediaType.APPLICATION_JSON_VALUE)
                .content("{\"jobUrl\":\"example.com/jobs/123\"}"))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.companyName").value("Acme"))
        .andExpect(jsonPath("$.jobUrl").value("https://example.com/jobs/123"))
        .andExpect(jsonPath("$.stage").value("initial"));

    verify(aiServiceClient).parseJob(any());
    assertThat(dsl.fetchCount(JOB_APPLICATIONS)).isZero();
    assertThat(dsl.fetchCount(APPLICATION_INTERVIEWS)).isZero();
  }

  @Test
  void distinctPrincipalsSubmittingTheSameUrlGetIndependentDraftsAndQuotas() throws Exception {
    var a =
        authService.loginWithGoogle(
            new com.offertrack.auth.GoogleIdentity(
                "subject-a", "draft-a@example.com", null, true, "example.com"));
    var b =
        authService.loginWithGoogle(
            new com.offertrack.auth.GoogleIdentity(
                "subject-b", "draft-b@example.com", null, true, "example.com"));
    var aCookie =
        new jakarta.servlet.http.Cookie(CookieService.ACCESS_TOKEN_COOKIE_NAME, a.accessToken());
    var bCookie =
        new jakarta.servlet.http.Cookie(CookieService.ACCESS_TOKEN_COOKIE_NAME, b.accessToken());
    String body = "{\"jobUrl\":\"example.com/jobs/123\"}";
    mockMvc
        .perform(
            post("/api/applications/draft")
                .with(csrf())
                .contentType(MediaType.APPLICATION_JSON)
                .content(body))
        .andExpect(status().isUnauthorized());
    mockMvc
        .perform(
            post("/api/applications/draft")
                .cookie(aCookie)
                .contentType(MediaType.APPLICATION_JSON)
                .content(body))
        .andExpect(status().isForbidden());
    verifyNoInteractions(aiServiceClient);
    when(aiServiceClient.parseJob(any()))
        .thenReturn(
            new ApplicationDraftResponse(
                "Draft A",
                "Engineer",
                "https://example.com/jobs/123",
                null,
                null,
                ApplicationStage.INITIAL,
                "Synthetic A",
                List.of(),
                List.of()),
            new ApplicationDraftResponse(
                "Draft B",
                "Engineer",
                "https://example.com/jobs/123",
                null,
                null,
                ApplicationStage.INITIAL,
                "Synthetic B",
                List.of(),
                List.of()));
    mockMvc
        .perform(
            post("/api/applications/draft")
                .with(csrf())
                .cookie(aCookie)
                .header("X-Expected-User-Id", a.response().user().id().toString())
                .contentType(MediaType.APPLICATION_JSON)
                .content(body))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.companyName").value("Draft A"));
    mockMvc
        .perform(
            post("/api/applications/draft")
                .with(csrf())
                .cookie(bCookie)
                .header("X-Expected-User-Id", b.response().user().id().toString())
                .contentType(MediaType.APPLICATION_JSON)
                .content(body))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.companyName").value("Draft B"));
    verify(rateLimitGuard).checkAiDraft(a.response().user().id());
    verify(rateLimitGuard).checkAiDraft(b.response().user().id());
    assertThat(dsl.fetchCount(JOB_APPLICATIONS)).isZero();
  }
}
