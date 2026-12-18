package com.offertrack;

import static com.offertrack.jooq.generated.tables.ApplicationInterviews.APPLICATION_INTERVIEWS;
import static com.offertrack.jooq.generated.tables.JobApplications.JOB_APPLICATIONS;
import static org.assertj.core.api.Assertions.assertThat;
import static org.springframework.security.test.web.servlet.request.SecurityMockMvcRequestPostProcessors.csrf;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.*;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;

import com.offertrack.auth.AuthService;
import com.offertrack.auth.CookieService;
import com.offertrack.auth.GoogleIdentity;
import jakarta.servlet.http.Cookie;
import java.util.List;
import java.util.UUID;
import org.jooq.DSLContext;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.boot.webmvc.test.autoconfigure.MockMvcPrint;
import org.springframework.context.annotation.Import;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.request.MockHttpServletRequestBuilder;
import tools.jackson.databind.json.JsonMapper;

@SpringBootTest(properties = "management.health.mail.enabled=false")
@AutoConfigureMockMvc(print = MockMvcPrint.NONE)
@Import(TestcontainersConfiguration.class)
class UserDataIsolationIntegrationTest {
  @Autowired MockMvc mvc;
  @Autowired AuthService auth;
  @Autowired DSLContext dsl;
  @Autowired JsonMapper json;
  private final java.util.Map<Cookie, UUID> userIds = new java.util.HashMap<>();

  @Test
  void ownedApplicationsAndInterviewsAreIsolatedAcrossHttpRoutes() throws Exception {
    Cookie a = signIn("owner-a");
    Cookie b = signIn("owner-b");
    String first = create(a, "SyntheticOwnerA");
    String second = create(a, "SecondOwnerA");
    String foreign = create(b, "SyntheticOwnerB");
    String foreignChild = child(b, foreign);
    String ownChild = child(a, first);
    String otherChild = child(a, second);
    var baselineParent =
        dsl.selectFrom(JOB_APPLICATIONS)
            .where(JOB_APPLICATIONS.ID.eq(UUID.fromString(foreign)))
            .fetchSingle();
    var baselineChildren =
        dsl.selectFrom(APPLICATION_INTERVIEWS)
            .where(APPLICATION_INTERVIEWS.APPLICATION_ID.eq(UUID.fromString(foreign)))
            .fetch();

    mvc.perform(
            get("/api/applications")
                .cookie(a)
                .header("X-Expected-User-Id", userIds.get(a).toString()))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.totalItems").value(2));
    mvc.perform(
            get("/api/applications?search=SyntheticOwnerB")
                .cookie(a)
                .header("X-Expected-User-Id", userIds.get(a).toString()))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.totalItems").value(0));
    mvc.perform(
            get("/api/applications?stage=applied&page=1&size=1")
                .cookie(a)
                .header("X-Expected-User-Id", userIds.get(a).toString()))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.totalItems").value(2))
        .andExpect(jsonPath("$.items.length()").value(1));
    for (String path :
        List.of(
            "/api/applications/board",
            "/api/applications/board/columns/applied",
            "/api/dashboard/summary",
            "/api/dashboard/applications-to-follow-up",
            "/api/dashboard/upcoming-interviews",
            "/api/dashboard/interviews-to-follow-up")) {
      String body =
          mvc.perform(get(path).cookie(a).header("X-Expected-User-Id", userIds.get(a).toString()))
              .andExpect(status().isOk())
              .andExpect(
                  header()
                      .string("Cache-Control", org.hamcrest.Matchers.containsString("no-store")))
              .andReturn()
              .getResponse()
              .getContentAsString();
      assertThat(body.contains("SyntheticOwnerB") || body.contains(foreign)).isFalse();
      mvc.perform(get(path).cookie(b).header("X-Expected-User-Id", userIds.get(b).toString()))
          .andExpect(status().isOk());
    }
    mvc.perform(
            get("/api/applications/" + foreign)
                .cookie(b)
                .header("X-Expected-User-Id", userIds.get(b).toString()))
        .andExpect(status().isOk());
    mvc.perform(
            get("/api/applications/" + foreign)
                .cookie(a)
                .header("X-Expected-User-Id", userIds.get(a).toString()))
        .andExpect(status().isNotFound());
    mvc.perform(
            get("/api/applications/" + UUID.randomUUID())
                .cookie(a)
                .header("X-Expected-User-Id", userIds.get(a).toString()))
        .andExpect(status().isNotFound());
    mvc.perform(
            get("/api/applications/" + first)
                .cookie(a)
                .header("X-Expected-User-Id", userIds.get(a).toString()))
        .andExpect(status().isOk());
    mvc.perform(
            get("/api/applications/" + foreign + "/interviews")
                .cookie(a)
                .header("X-Expected-User-Id", userIds.get(a).toString()))
        .andExpect(status().isNotFound());
    mvc.perform(
            get("/api/applications/" + foreign + "/interviews")
                .cookie(b)
                .header("X-Expected-User-Id", userIds.get(b).toString()))
        .andExpect(status().isOk());
    mvc.perform(delete("/api/applications/" + foreign).cookie(a)).andExpect(status().isForbidden());

    for (var rejected :
        List.of(
            delete("/api/applications/" + foreign),
            put("/api/applications/" + foreign)
                .contentType("application/json")
                .content(replacement(null)),
            patch("/api/applications/" + foreign + "/stage")
                .contentType("application/json")
                .content("{\"stage\":\"offer\"}"),
            patch("/api/applications/" + foreign + "/follow-up"),
            put("/api/applications/" + first)
                .contentType("application/json")
                .content(replacement(foreignChild)),
            put("/api/applications/" + first)
                .contentType("application/json")
                .content(replacement(otherChild)),
            interviewStatusRequest(first, foreignChild),
            interviewStatusRequest(foreign, foreignChild),
            interviewStatusRequest(first, otherChild),
            patch(interviewPath(first, foreignChild) + "/follow-up"),
            patch(interviewPath(foreign, ownChild) + "/follow-up"),
            patch(interviewPath(first, otherChild) + "/follow-up"))) {
      mvc.perform(
              rejected
                  .cookie(a)
                  .with(csrf())
                  .header("X-Expected-User-Id", userIds.get(a).toString()))
          .andExpect(status().isNotFound())
          .andExpect(
              header().string("Cache-Control", org.hamcrest.Matchers.containsString("no-store")));
      assertThat(
              dsl.selectFrom(JOB_APPLICATIONS)
                  .where(JOB_APPLICATIONS.ID.eq(UUID.fromString(foreign)))
                  .fetchSingle())
          .isEqualTo(baselineParent);
      assertThat(
              dsl.selectFrom(APPLICATION_INTERVIEWS)
                  .where(APPLICATION_INTERVIEWS.APPLICATION_ID.eq(UUID.fromString(foreign)))
                  .fetch())
          .isEqualTo(baselineChildren);
    }
    mvc.perform(
            interviewStatusRequest(first, ownChild)
                .cookie(a)
                .with(csrf())
                .header("X-Expected-User-Id", userIds.get(a).toString()))
        .andExpect(status().isOk());
    mvc.perform(
            patch("/api/applications/" + first + "/stage")
                .cookie(a)
                .with(csrf())
                .header("X-Expected-User-Id", userIds.get(a).toString())
                .contentType("application/json")
                .content("{\"stage\":\"offer\"}"))
        .andExpect(status().isOk());
    mvc.perform(get("/api/me").cookie(a))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.email").value("owner-a@example.com"));
    mvc.perform(get("/api/me").cookie(b))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.email").value("owner-b@example.com"));

    String settings =
        "{\"followUpAfterApplyingDays\":7,\"upcomingInterviewDays\":6,\"followUpAfterInterviewDays\":4,\"targetRole\":\"%s\"}";
    mvc.perform(
            put("/api/settings")
                .cookie(b)
                .with(csrf())
                .header("X-Expected-User-Id", userIds.get(b).toString())
                .contentType("application/json")
                .content(settings.formatted("Role B")))
        .andExpect(status().isOk());
    mvc.perform(
            put("/api/settings")
                .cookie(a)
                .with(csrf())
                .header("X-Expected-User-Id", userIds.get(a).toString())
                .contentType("application/json")
                .content(settings.formatted("Role A")))
        .andExpect(status().isOk());
    mvc.perform(
            get("/api/settings").cookie(a).header("X-Expected-User-Id", userIds.get(a).toString()))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.targetRole").value("Role A"));
    mvc.perform(
            get("/api/settings").cookie(b).header("X-Expected-User-Id", userIds.get(b).toString()))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.targetRole").value("Role B"));
    // Cookies switch silently to B while the mounted UI still expects A.
    for (String path :
        List.of(
            "/api/applications",
            "/api/applications/board",
            "/api/applications/board/columns/applied",
            "/api/applications/" + foreign,
            "/api/applications/" + foreign + "/interviews",
            "/api/dashboard/summary",
            "/api/dashboard/applications-to-follow-up",
            "/api/dashboard/upcoming-interviews",
            "/api/dashboard/interviews-to-follow-up",
            "/api/settings")) {
      var rejected =
          mvc.perform(get(path).cookie(b).header("X-Expected-User-Id", userIds.get(a).toString()))
              .andExpect(status().isForbidden())
              .andExpect(jsonPath("$.code").value("AUTH_IDENTITY_MISMATCH"))
              .andExpect(header().string("Cache-Control", "private, no-store"))
              .andReturn()
              .getResponse()
              .getContentAsString();
      assertThat(rejected).doesNotContain("SyntheticOwnerB", "Role B", foreignChild);
      mvc.perform(get(path).cookie(b).header("X-Expected-User-Id", userIds.get(b).toString()))
          .andExpect(status().isOk());
    }
    mvc.perform(get("/api/settings").cookie(b))
        .andExpect(status().isForbidden())
        .andExpect(jsonPath("$.code").value("AUTH_IDENTITY_MISMATCH"));
    mvc.perform(
            get("/api/settings")
                .cookie(b)
                .header("X-Expected-User-Id", userIds.get(b).toString(), userIds.get(a).toString()))
        .andExpect(status().isForbidden())
        .andExpect(jsonPath("$.code").value("AUTH_IDENTITY_MISMATCH"));
    mvc.perform(get("/api/me").cookie(b))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.email").value("owner-b@example.com"));
  }

  @Test
  void dashboardModulesAndCountsArePrincipalScopedWithQualifiedItems() throws Exception {
    Cookie a = signIn("dashboard-a");
    Cookie b = signIn("dashboard-b");
    for (var entry : java.util.Map.of(a, "Dashboard A", b, "Dashboard B").entrySet()) {
      var now = java.time.OffsetDateTime.now();
      createDashboardItem(
          entry.getKey(), entry.getValue() + " Applied", "applied", now.minusDays(50), null);
      createDashboardItem(
          entry.getKey(),
          entry.getValue() + " Upcoming",
          "interviewing",
          now.minusDays(10),
          now.plusDays(1));
      createDashboardItem(
          entry.getKey(),
          entry.getValue() + " Follow up",
          "interviewing",
          now.minusDays(40),
          now.minusDays(20));
    }
    mvc.perform(
            get("/api/dashboard/summary")
                .cookie(a)
                .header("X-Expected-User-Id", userIds.get(a).toString()))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.activeProcesses").value(3))
        .andExpect(jsonPath("$.interviewing").value(2))
        .andExpect(jsonPath("$.needsAttention").value(3));
    for (String path :
        List.of("applications-to-follow-up", "upcoming-interviews", "interviews-to-follow-up")) {
      String route = "/api/dashboard/" + path;
      var response =
          mvc.perform(get(route).cookie(a).header("X-Expected-User-Id", userIds.get(a).toString()))
              .andExpect(status().isOk())
              .andExpect(jsonPath("$.totalCount").value(1))
              .andExpect(jsonPath("$.items.length()").value(1))
              .andReturn()
              .getResponse()
              .getContentAsString();
      assertThat(response).contains("Dashboard A").doesNotContain("Dashboard B");
      mvc.perform(
              get(route + "?offset=1")
                  .cookie(a)
                  .header("X-Expected-User-Id", userIds.get(a).toString()))
          .andExpect(status().isOk())
          .andExpect(jsonPath("$.totalCount").value(1))
          .andExpect(jsonPath("$.items.length()").value(0));
      response =
          mvc.perform(get(route).cookie(b).header("X-Expected-User-Id", userIds.get(b).toString()))
              .andExpect(status().isOk())
              .andExpect(jsonPath("$.totalCount").value(1))
              .andReturn()
              .getResponse()
              .getContentAsString();
      assertThat(response).contains("Dashboard B").doesNotContain("Dashboard A");
    }
  }

  private void createDashboardItem(
      Cookie user,
      String marker,
      String stage,
      java.time.OffsetDateTime applied,
      java.time.OffsetDateTime interviewAt)
      throws Exception {
    String interviews =
        interviewAt == null
            ? ""
            : "{\"type\":\"hr\",\"status\":\"scheduled\",\"scheduledAt\":\"" + interviewAt + "\"}";
    mvc.perform(
            post("/api/applications")
                .cookie(user)
                .with(csrf())
                .header("X-Expected-User-Id", userIds.get(user).toString())
                .contentType("application/json")
                .content(
                    """
          {"companyName":"%s","positionTitle":"Engineer","stage":"%s","appliedAt":"%s","interviews":[%s]}
          """
                        .formatted(marker, stage, applied, interviews)))
        .andExpect(status().isCreated());
  }

  private Cookie signIn(String marker) {
    var login =
        auth.loginWithGoogle(
            new GoogleIdentity(marker, marker + "@example.com", marker, true, "example.com"));
    Cookie cookie = new Cookie(CookieService.ACCESS_TOKEN_COOKIE_NAME, login.accessToken());
    userIds.put(cookie, login.response().user().id());
    return cookie;
  }

  private String create(Cookie user, String marker) throws Exception {
    var response =
        mvc.perform(
                post("/api/applications")
                    .cookie(user)
                    .with(csrf())
                    .header("X-Expected-User-Id", userIds.get(user).toString())
                    .contentType("application/json")
                    .content(
                        """
          {"companyName":"%s","positionTitle":"Engineer","stage":"applied","interviews":[{"type":"hr","status":"initial"}]}
          """
                            .formatted(marker)))
            .andExpect(status().isCreated())
            .andReturn()
            .getResponse();
    return json.readTree(response.getContentAsString()).path("application").path("id").asText();
  }

  private String child(Cookie user, String parent) throws Exception {
    var response =
        mvc.perform(
                get("/api/applications/" + parent + "/interviews")
                    .cookie(user)
                    .header("X-Expected-User-Id", userIds.get(user).toString()))
            .andExpect(status().isOk())
            .andReturn()
            .getResponse();
    return json.readTree(response.getContentAsString()).get(0).path("id").asText();
  }

  private static String interviewPath(String parent, String child) {
    return "/api/applications/" + parent + "/interviews/" + child;
  }

  private static MockHttpServletRequestBuilder interviewStatusRequest(String parent, String child) {
    return patch(interviewPath(parent, child) + "/status")
        .contentType("application/json")
        .content("{\"status\":\"passed\"}");
  }

  private static String replacement(String child) {
    String item =
        child == null ? "" : "{\"id\":\"" + child + "\",\"type\":\"hr\",\"status\":\"initial\"}";
    return "{\"companyName\":\"Changed\",\"positionTitle\":\"Engineer\",\"interviews\":["
        + item
        + "]}";
  }
}
