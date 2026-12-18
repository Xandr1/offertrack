package com.offertrack.auth;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.catchThrowable;

import com.offertrack.config.WebProperties;
import com.offertrack.users.User;
import java.io.BufferedReader;
import java.io.BufferedWriter;
import java.io.InputStreamReader;
import java.io.OutputStreamWriter;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.KeyStore;
import java.time.OffsetDateTime;
import java.util.UUID;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import javax.net.ssl.KeyManagerFactory;
import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLSocket;
import javax.net.ssl.TrustManagerFactory;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.springframework.mail.MailException;
import org.springframework.mail.javamail.JavaMailSenderImpl;

class AuthMailTransportTest {
  @TempDir Path temp;
  private SSLContext serverContext;
  private SSLContext trustedContext;
  private SSLContext untrustedContext;

  @BeforeEach
  void certificates() throws Exception {
    var matching = certificate("matching", "ip:127.0.0.1");
    var other = certificate("other", "dns:wrong.invalid");
    serverContext = server(matching);
    trustedContext = client(matching);
    untrustedContext = client(other);
  }

  @Test
  void anonymousAndAuthenticatedStarttlsRequireAcceptedData() throws Exception {
    for (boolean authenticated : new boolean[] {false, true}) {
      var result = exchange(serverContext, trustedContext, true, authenticated, "250 accepted");
      assertThat(result.failure()).isNull();
      assertThat(result.sentData()).as(result.commands()).isTrue();
      assertThat(result.authenticated()).isEqualTo(authenticated);
      assertThat(result.plaintextMail()).isFalse();
    }
  }

  @Test
  void missingStarttlsAndUntrustedOrWrongHostCertificatesNeverSendAuthOrData() throws Exception {
    var matchingMissing = exchange(serverContext, trustedContext, false, true, "250 accepted");
    var untrusted = exchange(serverContext, untrustedContext, true, true, "250 accepted");
    var wrong = certificate("wrong-host", "dns:wrong.invalid");
    var wrongHost = exchange(server(wrong), client(wrong), true, true, "250 accepted");
    for (var result : new Result[] {matchingMissing, untrusted, wrongHost}) {
      assertThat(result.failure()).isInstanceOf(MailException.class);
      assertThat(result.authenticated() || result.sentData() || result.plaintextMail()).isFalse();
    }
  }

  @Test
  void smtpRefusalsAndUnknownDisconnectDoNotReturnAcceptance() throws Exception {
    for (String reply : new String[] {"450 retry", "550 refused", ""}) {
      var result = exchange(serverContext, trustedContext, true, false, reply);
      assertThat(result.failure()).isInstanceOf(MailException.class);
      assertThat(result.sentData()).as(result.commands()).isTrue();
      assertThat(AuthMailDispatcher.isPermanent((MailException) result.failure()))
          .isEqualTo(reply.startsWith("550"));
    }
  }

  @Test
  void temporaryAuthRejectionCanBeRetriedButDefinitiveRejectionIsPermanent() throws Exception {
    var temporary =
        exchange(
            serverContext,
            trustedContext,
            true,
            true,
            "250 accepted",
            "454 temporary authentication failure");
    assertThat(temporary.failure())
        .isInstanceOf(org.springframework.mail.MailAuthenticationException.class);
    assertThat(temporary.authenticated()).isTrue();
    assertThat(temporary.sentData()).isFalse();
    assertThat(AuthMailDispatcher.isPermanent((MailException) temporary.failure())).isFalse();
    var retried =
        exchange(serverContext, trustedContext, true, true, "250 accepted", "235 authenticated");
    assertThat(retried.failure()).isNull();
    assertThat(retried.sentData()).isTrue();
    var permanent =
        exchange(
            serverContext, trustedContext, true, true, "250 accepted", "535 credentials rejected");
    assertThat(permanent.failure())
        .isInstanceOf(org.springframework.mail.MailAuthenticationException.class);
    assertThat(permanent.authenticated()).isTrue();
    assertThat(permanent.sentData()).isFalse();
    assertThat(AuthMailDispatcher.isPermanent((MailException) permanent.failure())).isTrue();
    var unknown = exchange(serverContext, trustedContext, true, true, "250 accepted", "");
    assertThat(unknown.failure())
        .isInstanceOf(org.springframework.mail.MailAuthenticationException.class);
    assertThat(unknown.sentData()).isFalse();
    assertThat(AuthMailDispatcher.isPermanent((MailException) unknown.failure())).isFalse();
  }

  private Result exchange(
      SSLContext serverTls,
      SSLContext clientTls,
      boolean starttls,
      boolean authenticate,
      String dataReply)
      throws Exception {
    return exchange(serverTls, clientTls, starttls, authenticate, dataReply, "235 authenticated");
  }

  private Result exchange(
      SSLContext serverTls,
      SSLContext clientTls,
      boolean starttls,
      boolean authenticate,
      String dataReply,
      String authReply)
      throws Exception {
    try (var listener = new ServerSocket(0, 1, java.net.InetAddress.getByName("127.0.0.1"));
        var threads = Executors.newVirtualThreadPerTaskExecutor()) {
      listener.setSoTimeout(5000);
      var conversation = new Conversation();
      var future =
          threads.submit(
              () -> {
                try (Socket socket = listener.accept()) {
                  socket.setSoTimeout(5000);
                  converse(socket, serverTls, starttls, dataReply, authReply, conversation);
                } catch (java.io.IOException expectedForRejectedTlsOrDisconnect) {
                  conversation.commands.add(
                      expectedForRejectedTlsOrDisconnect.getClass().getSimpleName());
                  // A failed secure connection can close while the peer is negotiating TLS.
                }
                return null;
              });

      var sender = new JavaMailSenderImpl();
      sender.setHost("127.0.0.1");
      sender.setPort(listener.getLocalPort());
      var properties = sender.getJavaMailProperties();
      properties.put("mail.smtp.starttls.enable", "true");
      properties.put("mail.smtp.starttls.required", "true");
      properties.put("mail.smtp.ssl.checkserveridentity", "true");
      properties.put("mail.smtp.ssl.socketFactory", clientTls.getSocketFactory());
      properties.put("mail.smtp.connectiontimeout", "2000");
      properties.put("mail.smtp.timeout", "3000");
      properties.put("mail.smtp.writetimeout", "3000");
      if (authenticate) {
        sender.setUsername("synthetic-user");
        sender.setPassword("synthetic-password");
        properties.put("mail.smtp.auth.mechanisms", "PLAIN");
      }
      var web = new WebProperties();
      web.setUrl("http://127.0.0.1:13000");
      var mail = new AuthEmailService(sender, "test@example.invalid", web);
      var now = OffsetDateTime.now();
      var user =
          new User(UUID.randomUUID(), "recipient@example.invalid", null, null, now, now, now);
      Throwable failure = catchThrowable(() -> mail.sendPasswordChangedEmail(user));
      future.get(8, TimeUnit.SECONDS);
      return new Result(
          failure,
          conversation.sentData,
          conversation.secureAuth,
          conversation.plaintextMail,
          String.join(",", conversation.commands));
    }
  }

  private void converse(
      Socket socket,
      SSLContext tls,
      boolean starttls,
      String dataReply,
      String authReply,
      Conversation conversation)
      throws Exception {
    var io = new SmtpLines(socket);
    io.reply("220 loopback SMTP");
    String line = io.read();
    conversation.command(line);
    if (line == null || !line.startsWith("EHLO")) return;
    if (starttls) io.reply("250-loopback\r\n250-STARTTLS\r\n250 AUTH PLAIN");
    else io.reply("250-loopback\r\n250 AUTH PLAIN");
    line = io.read();
    conversation.command(line);
    if (line == null) return;
    if (!line.equals("STARTTLS")) {
      conversation.plaintextMail =
          line.startsWith("AUTH")
              || line.startsWith("MAIL")
              || line.startsWith("RCPT")
              || line.startsWith("DATA");
      return;
    }
    io.reply("220 begin TLS");
    try (var secure =
        (SSLSocket)
            tls.getSocketFactory().createSocket(socket, "127.0.0.1", socket.getPort(), true)) {
      secure.setUseClientMode(false);
      secure.startHandshake();
      io = new SmtpLines(secure);
      line = io.read();
      conversation.command(line);
      if (line == null || !line.startsWith("EHLO")) return;
      io.reply("250-loopback\r\n250 AUTH PLAIN");
      while ((line = io.read()) != null) {
        conversation.command(line);
        if (line.startsWith("AUTH PLAIN")) {
          conversation.secureAuth = true;
          if (line.equals("AUTH PLAIN")) {
            io.reply("334 ");
            io.read();
          }
          if (authReply.isEmpty()) return;
          io.reply(authReply);
        } else if (line.startsWith("MAIL FROM:") || line.startsWith("RCPT TO:")) {
          io.reply("250 accepted");
        } else if (line.equals("DATA")) {
          io.reply("354 mail data");
          while ((line = io.read()) != null && !line.equals(".")) {
            // Discard mail contents immediately.
          }
          conversation.sentData = ".".equals(line);
          if (dataReply.isEmpty()) return;
          io.reply(dataReply);
        } else if (line.equals("QUIT")) {
          io.reply("221 bye");
          return;
        } else if (line.equals("RSET")) {
          io.reply("250 reset");
        } else {
          io.reply("500 unsupported");
        }
      }
    }
  }

  private KeyStore certificate(String name, String san) throws Exception {
    Path file = temp.resolve(name + ".p12");
    String keytool = Path.of(System.getProperty("java.home"), "bin", "keytool").toString();
    var process =
        new ProcessBuilder(
                keytool,
                "-genkeypair",
                "-alias",
                "fixture",
                "-keyalg",
                "RSA",
                "-keysize",
                "2048",
                "-dname",
                "CN=fixture",
                "-ext",
                "SAN=" + san,
                "-validity",
                "1",
                "-storetype",
                "PKCS12",
                "-keystore",
                file.toString(),
                "-storepass",
                "fixture-password",
                "-keypass",
                "fixture-password",
                "-noprompt")
            .redirectErrorStream(true)
            .redirectOutput(ProcessBuilder.Redirect.DISCARD)
            .start();
    assertThat(process.waitFor(15, TimeUnit.SECONDS)).isTrue();
    assertThat(process.exitValue()).isZero();
    var store = KeyStore.getInstance("PKCS12");
    try (var input = Files.newInputStream(file)) {
      store.load(input, "fixture-password".toCharArray());
    }
    return store;
  }

  private static SSLContext server(KeyStore store) throws Exception {
    var keys = KeyManagerFactory.getInstance(KeyManagerFactory.getDefaultAlgorithm());
    keys.init(store, "fixture-password".toCharArray());
    var tls = SSLContext.getInstance("TLS");
    tls.init(keys.getKeyManagers(), null, null);
    return tls;
  }

  private static SSLContext client(KeyStore source) throws Exception {
    var trust = KeyStore.getInstance("PKCS12");
    trust.load(null, null);
    trust.setCertificateEntry("fixture", source.getCertificate("fixture"));
    var managers = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm());
    managers.init(trust);
    var tls = SSLContext.getInstance("TLS");
    tls.init(null, managers.getTrustManagers(), null);
    return tls;
  }

  private static final class SmtpLines {
    private final BufferedReader reader;
    private final BufferedWriter writer;

    SmtpLines(Socket socket) throws java.io.IOException {
      reader =
          new BufferedReader(
              new InputStreamReader(socket.getInputStream(), StandardCharsets.US_ASCII));
      writer =
          new BufferedWriter(
              new OutputStreamWriter(socket.getOutputStream(), StandardCharsets.US_ASCII));
    }

    String read() throws java.io.IOException {
      return reader.readLine();
    }

    void reply(String line) throws java.io.IOException {
      writer.write(line + "\r\n");
      writer.flush();
    }
  }

  private static final class Conversation {
    boolean secureAuth;
    boolean sentData;
    boolean plaintextMail;
    final java.util.List<String> commands = new java.util.ArrayList<>();

    void command(String line) {
      if (line == null) {
        commands.add("EOF");
        return;
      }
      String first = line.split(" ", 2)[0];
      commands.add(
          java.util.Set.of("EHLO", "STARTTLS", "MAIL", "RCPT", "DATA", "AUTH", "RSET", "QUIT")
                  .contains(first)
              ? first
              : "OTHER");
    }
  }

  private record Result(
      Throwable failure,
      boolean sentData,
      boolean authenticated,
      boolean plaintextMail,
      String commands) {}
}
