package com.khc.u2.intercptor;

import cn.hutool.core.util.StrUtil;
import com.khc.u2.Service.ConfigService;
import javax.servlet.http.HttpServletRequest;
import javax.servlet.http.HttpServletResponse;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.stereotype.Component;
import org.springframework.web.servlet.HandlerInterceptor;

@Component
public class TokenInterceptor implements HandlerInterceptor {
    @Autowired
    private ConfigService configService;

    @Override
    public boolean preHandle(HttpServletRequest request, HttpServletResponse response, Object handler) {
        String token = request.getHeader("token");
        if (token == null) token = request.getParameter("token");
        String configured = configService.getCurrentConfig().getWeb().getSignToken();
        return StrUtil.isNotBlank(configured) && configured.equals(token);
    }
}
