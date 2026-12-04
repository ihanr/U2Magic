import ch.qos.logback.classic.Logger;
import ch.qos.logback.classic.spi.ILoggingEvent;
import ch.qos.logback.core.read.ListAppender;
import com.khc.u2.Config.KhcProperties;
import com.khc.u2.Service.ConfigService;
import com.khc.u2.Service.U2Service;
import com.khc.u2.Util.ApiUtil;
import com.khc.u2.intercptor.TokenInterceptor;
import com.sun.net.httpserver.HttpServer;
import java.lang.reflect.Proxy;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicBoolean;
import javax.servlet.http.HttpServletRequest;
import org.slf4j.LoggerFactory;

public class U2LoggingCheck {
    public static void main(String[] args) throws Exception {
        String apiToken = "test-api-token";
        String webToken = "test-web-token";
        String wrongToken = "test-wrong-token";
        AtomicBoolean receivedToken = new AtomicBoolean();
        HttpServer server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        server.createContext("/api/v1/promotion", exchange -> {
            receivedToken.set(exchange.getRequestURI().getRawQuery().contains("token=" + apiToken));
            byte[] body = ("{\"state\":200,\"data\":{\"promotion\":["
                    + "{\"promotion_id\":12,\"torrent_id\":55},{\"promotion_id\":13,\"torrent_id\":56}]}}")
                    .getBytes(StandardCharsets.UTF_8);
            exchange.sendResponseHeaders(200, body.length);
            try (var output = exchange.getResponseBody()) {
                output.write(body);
            }
        });
        server.createContext("/api/v2/test", exchange -> {
            byte[] body = ("{\"code\":403,\"message\":\"" + apiToken + "\"}").getBytes(StandardCharsets.UTF_8);
            exchange.sendResponseHeaders(403, body.length);
            try (var output = exchange.getResponseBody()) {
                output.write(body);
            }
        });
        var appender = new ListAppender<ILoggingEvent>();
        appender.start();
        List<Logger> loggers = List.of(logger(U2Service.class), logger(ApiUtil.class), logger(TokenInterceptor.class));
        loggers.forEach(logger -> logger.addAppender(appender));
        server.start();
        try {
            String base = "http://127.0.0.1:" + server.getAddress().getPort();
            var config = new KhcProperties();
            config.getSite().setApitoken(apiToken);
            config.getSite().setKysdDomain(base);
            config.getWeb().setSignToken(webToken);
            var service = new ConfigService(config, null) {
                @Override public KhcProperties getCurrentConfig() { return config; }
            };

            var upstream = new U2Service();
            injectConfig(upstream, service);
            var promotions = upstream.getPromotionItems();
            require(receivedToken.get(), "API request lost its token");
            require(promotions.size() == 2 && promotions.getFirst().getPromotionId() == 13L,
                    "The upstream promotion list was not decoded and sorted");
            require(ApiUtil.requestUrl(base + "/api/v2/test?token=" + apiToken, Map.of()) == null,
                    "Failed request was accepted");

            var interceptor = new TokenInterceptor();
            injectConfig(interceptor, service);
            require(interceptor.preHandle(request("getHeader", webToken), null, null), "Valid header was rejected");
            require(interceptor.preHandle(request("getParameter", webToken), null, null), "Valid query token was rejected");
            require(!interceptor.preHandle(request("getHeader", wrongToken), null, null), "Invalid token was accepted");
            config.getWeb().setSignToken("");
            require(!interceptor.preHandle(request("getHeader", ""), null, null), "An empty token was accepted");
            for (ILoggingEvent event : appender.list) {
                String message = event.getFormattedMessage();
                require(!message.contains(apiToken) && !message.contains(webToken) && !message.contains(wrongToken),
                        "A credential was emitted to the application log");
            }
        } finally {
            server.stop(0);
            loggers.forEach(logger -> logger.detachAppender(appender));
            appender.stop();
        }
    }

    private static Logger logger(Class<?> type) {
        return (Logger) LoggerFactory.getLogger(type);
    }

    private static void injectConfig(Object target, ConfigService config) throws Exception {
        var field = target.getClass().getDeclaredField("configService");
        field.setAccessible(true);
        field.set(target, config);
    }

    private static HttpServletRequest request(String method, String token) {
        return (HttpServletRequest) Proxy.newProxyInstance(HttpServletRequest.class.getClassLoader(),
                new Class<?>[]{HttpServletRequest.class}, (proxy, invoked, args) ->
                        method.equals(invoked.getName()) ? token : null);
    }

    private static void require(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }
}
