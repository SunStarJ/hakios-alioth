package com.hakios.switcher;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;

/** Pure checks: no shell commands and no ability to change a slot. */
public final class Preflight {
    public static final class Check {
        public final String label;
        public final boolean passed;
        Check(String label, boolean passed) { this.label = label; this.passed = passed; }
    }
    public static final class Result {
        public final List<Check> checks = new ArrayList<>();
        public boolean ready = true;
        void add(String label, boolean passed) { checks.add(new Check(label, passed)); ready &= passed; }
    }
    private static boolean hash(String value) { return value != null && value.matches("[0-9a-f]{64}"); }
    private static boolean equal(Map<String, String> a, String key, Map<String, String> b, String other) {
        return a.get(key) != null && a.get(key).equals(b.get(other));
    }
    public static Result evaluate(Map<String, String> facts, Map<String, String> installed) {
        Result r = new Result();
        r.add("Root 授权", "0".equals(facts.get("uid")));
        boolean device = "alioth".equals(facts.get("device")) || "aliothin".equals(facts.get("device"));
        r.add("Redmi K40 / POCO F3 机型", device);
        boolean profile = "1".equals(installed.get("version"))
                && "installed".equals(installed.get("status"))
                && "true".equals(installed.get("verified_ios_boot"))
                && equal(facts, "device", installed, "device");
        r.add("常驻 iOS 已安装并完成启动验证", profile);
        String android = installed.get("android_slot"), ios = installed.get("ios_slot");
        boolean pair = ("_a".equals(android) && "_b".equals(ios)) || ("_b".equals(android) && "_a".equals(ios));
        r.add("当前 Android 启动槽", pair && equal(facts, "slot", installed, "android_slot"));
        boolean androidHash = hash(installed.get("android_boot_sha256"))
                && equal(facts, "android_boot_sha256", installed, "android_boot_sha256");
        r.add("Android 恢复路径完整", androidHash);
        boolean iosHash = hash(installed.get("ios_boot_sha256"))
                && equal(facts, "ios_boot_sha256", installed, "ios_boot_sha256");
        r.add("iOS 引导镜像完整", iosHash);
        r.add("安装记录权限", "0:600".equals(facts.get("manifest_mode")));
        r.add("切换服务完整", hash(installed.get("control_sha256"))
                && equal(facts, "control_sha256", installed, "control_sha256")
                && "0:700".equals(facts.get("control_mode")));
        r.add("存储布局与启动数据", "ok".equals(facts.get("storage_check")));
        int battery = -1;
        try { battery = Integer.parseInt(facts.get("battery")); } catch (Exception ignored) { }
        r.add("电量或外接电源", battery >= 20 || "1".equals(facts.get("charging")));
        return r;
    }
    private Preflight() { }
}
