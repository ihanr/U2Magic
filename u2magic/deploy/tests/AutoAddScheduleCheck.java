import cn.hutool.json.JSONUtil;
import com.khc.u2.Config.KhcProperties;
import com.khc.u2.Service.ConfigService;
import com.khc.u2.Service.U2Service;
import com.khc.u2.Util.FileDatabase;
import com.khc.u2.Util.TorrentXmlUtil;
import com.khc.u2.Util.domain.TorrentInfo;
import com.khc.u2.model.PromotionItem;
import com.khc.u2.task.AutoAddSchedule;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.LocalDateTime;
import java.util.ArrayList;
import java.util.List;

public class AutoAddScheduleCheck {
    public static void main(String[] args) throws Exception {
        Path path = Path.of(args[0]);
        FileDatabase db = new FileDatabase(path.toString());
        db.put("LastPromotionId", 100L);
        KhcProperties config = new KhcProperties();
        config.getSchedule().setEnable(true);
        config.getBusiness().setTorrentMinSize(1L);
        config.getBusiness().setTorrentMaxSize(100L);

        Feed feed = new Feed();
        feed.items = List.of(promotion(104), promotion(103), promotion(102), promotion(101));
        schedule(db, config, feed).executeTask();
        require(db.get("LastPromotionId", Long.class) == 104L, "The failed item blocked the cursor");
        require(feed.requested.equals(List.of(101L, 102L, 103L, 104L)), "Later promotions were blocked");
        var saved = JSONUtil.parseArray(db.get("PendingPromotions", String.class));
        require(saved.size() == 3, "Failed details and unavailable qB nodes must be queued");
        require(saved.getJSONObject(2).getLong("promotionId") == 103L, "Unavailable qB item was lost");

        // Reopen the database and empty the feed to simulate restart and window rollover.
        db = new FileDatabase(path.toString());
        feed.items = List.of();
        feed.requested.clear();
        schedule(db, config, feed).executeTask();
        require(feed.requested.isEmpty(), "The retry delay was lost on restart");

        // A flat array written by the legacy version has no retry metadata.
        var expired = promotion(200);
        expired.setExpirationTime(LocalDateTime.now().minusMinutes(1));
        db.put("PendingPromotions", JSONUtil.toJsonStr(
            List.of(expired, promotion(201), promotion(202), promotion(203))));
        feed.recovered = true;
        schedule(db, config, feed).executeTask();
        require(feed.requested.equals(List.of(201L, 202L)), "Expired or excess pending entries were attempted");
        feed.requested.clear();
        schedule(db, config, feed).executeTask();
        require(feed.requested.equals(List.of(203L)), "Remaining backlog was not retried");
        require(db.get("PendingPromotions", String.class) == null, "Resolved items stayed in the queue");

        // Force an atomic write failure and ensure neither memory nor disk advances the cursor.
        Path moved = path.resolveSibling("saved.json");
        Files.move(path, moved);
        Files.createDirectory(path);
        Files.writeString(path.resolve("occupied"), "test");
        try {
            db.put("LastPromotionId", 105L);
            throw new AssertionError("Database swallowed a write failure");
        } catch (java.io.UncheckedIOException expected) {
            require(db.get("LastPromotionId", Long.class) == 104L, "Failed commit mutated the cursor");
        }
        require(new FileDatabase(moved.toString()).get("LastPromotionId", Long.class) == 104L,
                "Failed commit changed the persisted cursor");
    }

    private static AutoAddSchedule schedule(FileDatabase db, KhcProperties config, Feed feed) {
        return new AutoAddSchedule(null, null, feed, db, new ConfigService(config, null) {
            @Override public KhcProperties getCurrentConfig() { return config; }
        }, new TorrentXmlUtil() {
            @Override public com.khc.u2.Util.domain.TorrentSuccessRecords.TorrentSuccessRecord
                    checkTorrentExists(Long torrentId, Long promotionId) { return null; }
        });
    }

    private static PromotionItem promotion(long id) {
        var item = new PromotionItem();
        item.setPromotionId(id);
        item.setTorrentId(id);
        item.setPromotionType("魔法");
        item.setForUserName("所有人");
        item.setExpirationTime(LocalDateTime.now().plusMinutes(30));
        return item;
    }

    private static class Feed extends U2Service {
        List<PromotionItem> items;
        final List<Long> requested = new ArrayList<>();
        boolean recovered;

        @Override public List<PromotionItem> getPromotionItems() { return items; }

        @Override public TorrentInfo getTorrentDetailByApi(Long id) {
            requested.add(id);
            if (!recovered && id == 101L) return null;
            if (!recovered && id == 102L) return TorrentInfo.builder().build();
            if (!recovered && id == 103L) {
                return TorrentInfo.builder().torrentId(id).torrentSeeders(1).upRate(2.0).downRate(0.0)
                        .torrentSize(50L).build();
            }
            return TorrentInfo.builder().torrentSeeders(99).upRate(0.0).downRate(1.0)
                    .torrentSize(50L).build();
        }

        @Override public TorrentInfo getTorrentDetail(Long id) { return null; }
    }

    private static void require(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }
}
