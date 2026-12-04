package com.khc.u2.Util;

import cn.hutool.core.convert.Convert;
import cn.hutool.core.util.ClassUtil;
import cn.hutool.json.JSONUtil;
import java.io.IOException;
import java.io.UncheckedIOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.StandardCopyOption;
import java.util.HashMap;
import java.util.Map;
import java.util.Objects;

public class FileDatabase {
    private final Path path;
    private Map<String, Object> data = new HashMap<>();

    public FileDatabase(String dbFilePath) {
        this.path = Path.of(dbFilePath).toAbsolutePath();
        try {
            Files.createDirectories(path.getParent());
            if (Files.notExists(path)) {
                save(data);
            } else {
                data.putAll(JSONUtil.parseObj(Files.readString(path)));
            }
        } catch (IOException exception) {
            throw new UncheckedIOException("文件数据库读取失败", exception);
        }
    }

    public synchronized <T> T get(String key, Class<T> type) {
        Object value = data.get(key);
        if (value == null) return null;
        if (ClassUtil.isBasicType(type)) return Convert.convert(type, value);
        if (value instanceof Map) return JSONUtil.toBean(JSONUtil.toJsonStr(value), type);
        return type.cast(value);
    }

    public synchronized void put(String key, Object value) {
        Map<String, Object> next = new HashMap<>(data);
        next.put(Objects.requireNonNull(key), Objects.requireNonNull(value));
        save(next);
    }

    public synchronized boolean contains(String key) {
        return data.containsKey(key);
    }

    public synchronized void remove(String key) {
        if (!data.containsKey(key)) return;
        Map<String, Object> next = new HashMap<>(data);
        next.remove(key);
        save(next);
    }

    public synchronized void clear() {
        save(new HashMap<>());
    }

    private void save(Map<String, Object> next) {
        try {
            Path temp = Files.createTempFile(path.getParent(), ".u2magic-db-", ".tmp");
            try {
                Files.writeString(temp, JSONUtil.toJsonPrettyStr(next));
                Files.move(temp, path, StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING);
            } finally {
                Files.deleteIfExists(temp);
            }
            data = next;
        } catch (IOException exception) {
            throw new UncheckedIOException("文件数据库保存失败", exception);
        }
    }
}
