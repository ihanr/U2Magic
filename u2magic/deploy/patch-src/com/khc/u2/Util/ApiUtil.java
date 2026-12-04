package com.khc.u2.Util;

import cn.hutool.core.util.StrUtil;
import cn.hutool.http.HttpRequest;
import cn.hutool.http.HttpResponse;
import cn.hutool.json.JSONArray;
import cn.hutool.json.JSONObject;
import cn.hutool.json.JSONUtil;
import java.net.URI;
import java.util.Collections;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

public class ApiUtil {
    private static final Logger log = LoggerFactory.getLogger(ApiUtil.class);

    public static <T> T getApiResult(String url, Map<String, String> header, String key, Class<T> clazz) {
        JSONObject jsonObject = ApiUtil.requestUrl(url, header);
        if (jsonObject == null) {
            return null;
        }
        JSONObject data = jsonObject.getJSONObject("data").getJSONObject(key);
        return JSONUtil.toBean(data, clazz);
    }

    public static <T> List<T> getApiListResult(String url, Map<String, String> header, String key, Class<T> clazz) {
        JSONObject jsonObject = ApiUtil.requestUrl(url, header);
        if (jsonObject == null) {
            return Collections.emptyList();
        }
        JSONArray data = jsonObject.getJSONObject("data").getJSONArray(key);
        return JSONUtil.toList(data, clazz);
    }

    public static JSONObject requestUrl(String url, Map<String, String> header) {
        log.info("请求U2接口: {}", URI.create(url).getRawPath());
        try (HttpResponse response = HttpRequest.get(url).timeout(5000).headerMap(header, false).execute()) {
            String body = response.body();
            if (StrUtil.isBlank(body)) {
                log.info("U2接口调用失败，HTTP 状态: {}", response.getStatus());
                return null;
            }
            JSONObject result = JSONUtil.parseObj(body);
            Integer state = result.getInt("state");
            Integer code = result.getInt("code");
            if (!Objects.equals(state, 200) && !Objects.equals(code, 200)) {
                log.error("U2 接口请求失败，HTTP 状态: {}, 接口状态: {}",
                        response.getStatus(), code != null ? code : state);
                return null;
            }
            return result;
        }
    }
}
