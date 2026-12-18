package com.offertrack.config;

import com.offertrack.auth.CurrentUser;
import com.offertrack.errors.ApiErrorResponse;
import jakarta.servlet.FilterChain;
import jakarta.servlet.ServletException;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import java.io.IOException;
import java.util.Set;
import org.springframework.http.MediaType;
import org.springframework.security.core.context.SecurityContextHolder;
import org.springframework.web.filter.OncePerRequestFilter;
import org.springframework.web.util.UrlPathHelper;
import tools.jackson.databind.ObjectMapper;

/** Prevents a stale UI from accessing data through a different authenticated account. */
final class ExpectedAccountFilter extends OncePerRequestFilter {
  static final String HEADER = "X-Expected-User-Id";
  private static final Set<String> SAFE_METHODS = Set.of("GET", "HEAD", "OPTIONS", "TRACE");
  private final ObjectMapper objectMapper;

  ExpectedAccountFilter(ObjectMapper objectMapper) {
    this.objectMapper = objectMapper;
  }

  @Override
  protected boolean shouldNotFilter(HttpServletRequest request) {
    String path = UrlPathHelper.defaultInstance.getPathWithinApplication(request);
    if ("OPTIONS".equals(request.getMethod())) return true;
    if (path.equals("/api/me") || path.equals("/auth/logout-all")) {
      return SAFE_METHODS.contains(request.getMethod());
    }
    return !path.startsWith("/api/");
  }

  @Override
  protected void doFilterInternal(
      HttpServletRequest request, HttpServletResponse response, FilterChain chain)
      throws ServletException, IOException {
    var authentication = SecurityContextHolder.getContext().getAuthentication();
    var values = request.getHeaders(HEADER);
    if (authentication != null
        && authentication.getPrincipal() instanceof CurrentUser user
        && values.hasMoreElements()
        && user.id().toString().equals(values.nextElement())
        && !values.hasMoreElements()) {
      chain.doFilter(request, response);
      return;
    }
    response.setStatus(403);
    response.setContentType(MediaType.APPLICATION_JSON_VALUE);
    response.setHeader("Cache-Control", "private, no-store");
    objectMapper.writeValue(
        response.getOutputStream(),
        ApiErrorResponse.of(
            403,
            "AUTH_IDENTITY_MISMATCH",
            "Request account does not match the authenticated session.",
            request.getRequestURI()));
  }
}
