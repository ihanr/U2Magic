package com.khc.u2.Service;

import cn.hutool.core.date.LocalDateTimeUtil;
import cn.hutool.core.util.NumberUtil;
import cn.hutool.core.util.StrUtil;
import cn.hutool.http.HttpRequest;
import cn.hutool.http.HttpResponse;
import cn.hutool.json.JSONArray;
import cn.hutool.json.JSONObject;
import cn.hutool.json.JSONUtil;
import com.khc.u2.Config.KhcProperties;
import com.khc.u2.Util.ApiUtil;
import com.khc.u2.Util.MsTimeFormatter;
import com.khc.u2.Util.StorageConvertUtil;
import com.khc.u2.Util.TorrentRateParserUtil;
import com.khc.u2.Util.domain.RateResult;
import com.khc.u2.Util.domain.TorrentInfo;
import com.khc.u2.model.PromotionItem;
import com.khc.u2.model.Summary;
import com.khc.u2.model.TorrentDetail;
import java.time.LocalDateTime;
import java.time.format.DateTimeFormatter;
import java.time.temporal.ChronoUnit;
import java.util.Collections;
import java.util.Comparator;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.stream.Collectors;
import org.jsoup.Jsoup;
import org.jsoup.nodes.Document;
import org.jsoup.nodes.TextNode;
import org.jsoup.select.Elements;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.stereotype.Service;

@Service
public class U2Service {
    private static final Logger log = LoggerFactory.getLogger(U2Service.class);
    @Autowired
    private ConfigService configService;

    public List<PromotionItem> getPromotionItems() {
        KhcProperties.SiteProperties site = this.configService.getCurrentConfig().getSite();
        String endpoint = "/api/v1/promotion";
        String url = String.format("%s%s?uid=%s&token=%s&scope=public&maximum=30",
                site.getKysdDomain(), endpoint, site.getUid(), site.getApitoken());
        log.info("U2 接口调用 {}", endpoint);
        try (HttpResponse response = HttpRequest.get(url).timeout(10000).execute()) {
            String body = response.body();
            if (response.getStatus() != 200 || StrUtil.isBlank(body)) {
                log.warn("U2 魔法列表请求失败，HTTP 状态: {}", response.getStatus());
                return Collections.emptyList();
            }
            JSONObject payload = JSONUtil.parseObj(body);
            Integer state = payload.getInt("state");
            if (!Objects.equals(state, 200)) {
                log.warn("U2 魔法列表请求失败，接口状态: {}", state);
                return Collections.emptyList();
            }
            JSONArray promotions = payload.getJSONObject("data").getJSONArray("promotion");
            return JSONUtil.toList(promotions, PromotionItem.class).stream()
                    .filter(item -> item != null && item.getPromotionId() != null)
                    .sorted(Comparator.comparing(PromotionItem::getPromotionId).reversed())
                    .collect(Collectors.toList());
        } catch (Exception exception) {
            log.error("拉取魔法列表失败: {}", exception.getClass().getSimpleName());
            return Collections.emptyList();
        }
    }

    public TorrentInfo getTorrentDetailByApi(Long torrentId) {
        KhcProperties.SiteProperties site = this.configService.getCurrentConfig().getSite();
        try {
            String base = StrUtil.removeSuffix(site.getKysdDomain(), "/");
            String summaryUrl = String.format("%s/api/v2/promotions/summary?torrent_id=%s&valid_uid=%s",
                    base, torrentId, site.getUid());
            Map<String, String> header = Map.of("Authorization", "Bearer " + site.getApitoken());
            Summary summary = ApiUtil.getApiResult(summaryUrl, header, "summary", Summary.class);
            if (summary == null) {
                log.info("计算魔法叠加请求失败！");
                return null;
            }

            TorrentDetail torrent = ApiUtil.getApiResult(
                    base + "/api/v2/torrents/" + torrentId, header, "torrent", TorrentDetail.class);
            if (torrent == null) {
                log.info("获取种子详情请求失败！");
                return null;
            }
            TorrentInfo info = TorrentInfo.builder()
                    .torrentId(torrentId)
                    .torrentName(StrUtil.trim(torrent.getTitle()))
                    .torrentTitle(StrUtil.trim(torrent.getSubtitle()))
                    .torrentType(StrUtil.trim(torrent.getCategory()))
                    .torrentUploadTime(torrent.getUploadedAt())
                    .torrentUploadTimeAgo(MsTimeFormatter.format(LocalDateTimeUtil.between(
                            torrent.getUploadedAt(), LocalDateTime.now(), ChronoUnit.MILLIS)) + "前")
                    .torrentSize(torrent.getTorrentSize())
                    .torrentSizeShow(NumberUtil.div(torrent.getTorrentSize().doubleValue(), 1_073_741_824.0, 2) + " Gib")
                    .torrentSeeders(torrent.getSeeders())
                    .torrentLeechers(torrent.getLeechers())
                    .downRate(summary.getRatio().getDownRate())
                    .upRate(summary.getRatio().getUpRate())
                    .detailUrl(detailUrl(site, torrentId))
                    .build();
            log.debug("获取种子详情成功, 种子id={}, 种子信息:{}", torrentId, info);
            return info;
        } catch (Exception exception) {
            log.error("获取种子信息失败: {}", exception.getClass().getSimpleName());
            return null;
        }
    }

    public TorrentInfo getTorrentDetail(Long torrentId) {
        KhcProperties.SiteProperties site = this.configService.getCurrentConfig().getSite();
        String url = detailUrl(site, torrentId);
        try {
            Document doc = Jsoup.connect(url)
                    .header("Cookie", site.getCookie())
                    .userAgent("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                            + "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36")
                    .timeout(site.getRequestTimeout())
                    .get();
            Elements free = doc.select("td.rowhead:matches(流量優惠|流量优惠)").next("td.rowfollow");
            String freeText = free.selectFirst("a.faqlink:matches(優惠歷史|优惠历史)").previousSibling().toString();
            RateResult rate = RateResult.DEFAULT_RATE_RESULT;
            Elements images = free.select("img");
            if (!images.isEmpty() && !freeText.contains("普通")) {
                rate = TorrentRateParserUtil.parseRate(images.first().attr("alt"), images);
            }
            String name = doc.selectFirst("td#outer>h1#top").text().trim();
            String title = doc.select("td.rowhead:matches(副标题|副標題)").next("td.rowfollow").text().trim();
            Elements details = doc.select("td.rowhead:matches(基本資訊|基本信息)").next("td.rowfollow");
            Elements uploaded = details.select("b:matches(發佈時間:|发布时间:|發布時間:)").next("time");
            String size = ((TextNode) details.first().selectFirst("b:contains(大小)").nextSibling()).text().trim();
            String type = ((TextNode) details.selectFirst("b:matches(類型:|类型:)").nextSibling()).text().trim();
            Elements peers = doc.select("div#peercount");
            String seeders = peers.select("b:matches(做种者|做種者)").text().trim();
            String leechers = peers.select("b:matches(下载者|下載者)").text().trim();
            TorrentInfo info = TorrentInfo.builder()
                    .torrentId(torrentId)
                    .torrentName(name)
                    .torrentTitle(title)
                    .torrentType(type)
                    .torrentUploadTime(LocalDateTimeUtil.parse(uploaded.attr("title"),
                            DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm:ss")))
                    .torrentUploadTimeAgo(StrUtil.trim(uploaded.text()))
                    .torrentSize(StorageConvertUtil.toByte(size))
                    .torrentSizeShow(size)
                    .torrentSeeders(NumberUtil.parseInt(seeders))
                    .torrentLeechers(NumberUtil.parseInt(leechers))
                    .downRate(rate.getDownRate())
                    .upRate(rate.getUpRate())
                    .detailUrl(url)
                    .build();
            log.debug("获取种子详情成功, 种子id={}, 种子信息:{}", torrentId, info);
            return info;
        } catch (Exception exception) {
            log.error("获取种子信息失败: {}", exception.getClass().getSimpleName());
            return null;
        }
    }

    private String detailUrl(KhcProperties.SiteProperties site, Long torrentId) {
        return site.getWebDomain() + "//details.php?id=" + torrentId + "&hits=1";
    }
}
