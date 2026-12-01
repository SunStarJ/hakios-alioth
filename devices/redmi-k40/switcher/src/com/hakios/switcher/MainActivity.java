package com.hakios.switcher;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.Intent;
import android.content.IntentFilter;
import android.graphics.Color;
import android.os.BatteryManager;
import android.os.Bundle;
import android.view.View;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.util.HashMap;
import java.util.Iterator;
import java.util.Map;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import org.json.JSONObject;

public class MainActivity extends Activity {
    private final java.util.concurrent.ExecutorService worker = Executors.newSingleThreadExecutor();
    private TextView status, checks;
    private Button inspect, switchButton;
    private Map<String, String> verifiedProfile;
    private boolean busy;

    private int dp(int n) { return (int)(n * getResources().getDisplayMetrics().density); }
    private TextView text(String s, int size, int color) {
        TextView v = new TextView(this); v.setText(s); v.setTextSize(size); v.setTextColor(color);
        v.setPadding(0, dp(10), 0, dp(10)); return v;
    }
    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().setStatusBarColor(0xfff4f6fa);
        getWindow().getDecorView().setSystemUiVisibility(View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR);
        LinearLayout root = new LinearLayout(this); root.setOrientation(LinearLayout.VERTICAL);
        root.setPadding(dp(24), dp(24), dp(24), dp(24)); root.setBackgroundColor(0xfff4f6fa);
        root.addView(text("系统切换", 28, 0xff152238));
        root.addView(text("保留 Android，按需启动 iOS", 16, 0xff526078));
        status = text("切换前先检查设备和安装状态", 18, 0xff152238); root.addView(status);
        checks = text("点击下方按钮开始检查。首次使用需要授予 Root 权限。", 15, 0xff526078);
        ScrollView scroll = new ScrollView(this); scroll.addView(checks);
        root.addView(scroll, new LinearLayout.LayoutParams(-1, 0, 1));
        inspect = new Button(this); inspect.setText("检查设备"); root.addView(inspect);
        switchButton = new Button(this); switchButton.setText("切换到 iOS 并重启");
        switchButton.setEnabled(false); root.addView(switchButton);
        root.addView(text("检查不通过时不会修改启动槽。", 13, 0xff526078));
        setContentView(root);
        inspect.setOnClickListener(v -> inspect());
        switchButton.setOnClickListener(v -> new AlertDialog.Builder(this)
                .setTitle("重启到 iOS？")
                .setMessage("请先保存正在使用的应用。系统会再次检查安装数据，全部通过后才切换并重启。")
                .setNegativeButton("取消", null).setPositiveButton("检查并重启", (d, w) -> switchSystem()).show());
    }
    private static String shell(String script) throws Exception {
        Process p = new ProcessBuilder("su", "-c", "sh").redirectErrorStream(true).start();
        ByteArrayOutputStream data = new ByteArrayOutputStream();
        Thread reader = new Thread(() -> {
            try (InputStream input = p.getInputStream()) {
                byte[] b = new byte[4096]; int n;
                while ((n = input.read(b)) != -1) {
                    if (data.size() + n <= 1024 * 1024) data.write(b, 0, n);
                }
            } catch (Exception ignored) { }
        });
        reader.start();
        p.getOutputStream().write(script.getBytes(StandardCharsets.UTF_8)); p.getOutputStream().close();
        if (!p.waitFor(90, TimeUnit.SECONDS)) { p.destroyForcibly(); reader.join(2000); throw new Exception("Root 请求或设备检查超时"); }
        reader.join(2000);
        String result = data.toString("UTF-8");
        if (p.exitValue() != 0) throw new Exception("Root 检查失败，请确认已授权。返回码：" + p.exitValue());
        return result;
    }
    private static final String PROBE =
            "set -eu\n" +
            "echo uid=$(id -u)\n" +
            "echo device=$(getprop ro.product.device)\n" +
            "echo slot=$(getprop ro.boot.slot_suffix)\n" +
            "P=/data/adb/hakios\n" +
            "if [ -f $P/install.json ] && [ ! -L $P/install.json ]; then\n" +
            " echo manifest_mode=$(stat -c '%u:%a' $P/install.json)\n" +
            " echo __MANIFEST_BEGIN__\ncat $P/install.json\necho\necho __MANIFEST_END__\n" +
            "fi\n" +
            "for s in a b; do\n" +
            " echo boot_${s}_sha256=$(sha256sum /dev/block/by-name/boot_$s | cut -d' ' -f1)\n" +
            "done\n" +
            "if [ -f $P/control ] && [ ! -L $P/control ]; then\n" +
            " echo control_mode=$(stat -c '%u:%a' $P/control)\n" +
            " echo control_sha256=$(sha256sum $P/control | cut -d' ' -f1)\n" +
            "fi\n";

    private void setBusy(boolean value) {
        busy = value; inspect.setEnabled(!value); switchButton.setEnabled(false);
    }
    private static Map<String, String> manifest(String output) throws Exception {
        Map<String, String> result = new HashMap<>();
        int begin = output.indexOf("__MANIFEST_BEGIN__\n"), end = output.indexOf("__MANIFEST_END__");
        if (begin >= 0 && end > begin) {
            JSONObject obj = new JSONObject(output.substring(begin + "__MANIFEST_BEGIN__\n".length(), end).trim());
            Iterator<String> keys = obj.keys();
            while (keys.hasNext()) { String key = keys.next(); result.put(key, obj.get(key).toString()); }
        }
        return result;
    }
    private Map<String, String> facts(String output, Map<String, String> profile) {
        Map<String, String> values = new HashMap<>();
        for (String line : output.split("\n")) {
            int at = line.indexOf('='); if (at > 0) values.put(line.substring(0, at), line.substring(at + 1).trim());
        }
        String a = profile.get("android_slot"), i = profile.get("ios_slot");
        if ("_a".equals(a) || "_b".equals(a)) values.put("android_boot_sha256", values.get("boot" + a + "_sha256"));
        if ("_a".equals(i) || "_b".equals(i)) values.put("ios_boot_sha256", values.get("boot" + i + "_sha256"));
        Intent battery = registerReceiver(null, new IntentFilter(Intent.ACTION_BATTERY_CHANGED));
        if (battery != null) {
            int level = battery.getIntExtra(BatteryManager.EXTRA_LEVEL, -1);
            int scale = battery.getIntExtra(BatteryManager.EXTRA_SCALE, 100);
            values.put("battery", Integer.toString(scale > 0 ? level * 100 / scale : -1));
            values.put("charging", battery.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0) != 0 ? "1" : "0");
        }
        return values;
    }
    private static boolean controlTrusted(Map<String, String> f, Map<String, String> p) {
        String hash = p.get("control_sha256");
        return "0:600".equals(f.get("manifest_mode")) && "0:700".equals(f.get("control_mode"))
                && hash != null && hash.matches("[0-9a-f]{64}") && hash.equals(f.get("control_sha256"));
    }
    private void inspect() {
        if (busy) return; setBusy(true); verifiedProfile = null; status.setText("正在检查，请稍候…");
        worker.execute(() -> {
            try {
                String output = shell(PROBE);
                Map<String, String> profile = manifest(output), facts = facts(output, profile);
                if (controlTrusted(facts, profile)) {
                    String hash = profile.get("control_sha256");
                    String checked = shell("set -eu\n[ \"$(sha256sum /data/adb/hakios/control | cut -d' ' -f1)\" = '" + hash
                            + "' ]\n/data/adb/hakios/control check\n");
                    facts.put("storage_check", checked.trim().equals("ok") ? "ok" : "failed");
                }
                Preflight.Result result = Preflight.evaluate(facts, profile);
                StringBuilder rows = new StringBuilder();
                for (Preflight.Check check : result.checks) rows.append(check.passed ? "✓  " : "○  ").append(check.label).append("\n\n");
                runOnUiThread(() -> {
                    setBusy(false); checks.setText(rows.toString());
                    status.setText(result.ready ? "全部检查通过，可以切换" : "尚未满足切换条件");
                    if (profile.isEmpty()) status.setText("常驻 iOS 尚未安装，暂不可切换");
                    verifiedProfile = result.ready ? profile : null; switchButton.setEnabled(result.ready);
                });
            } catch (Exception e) { fail(e.getMessage()); }
        });
    }
    private void switchSystem() {
        if (busy || verifiedProfile == null) return;
        String hash = verifiedProfile.get("control_sha256");
        setBusy(true); status.setText("再次校验，通过后重启…");
        worker.execute(() -> {
            try {
                // The root service must repeat every preflight atomically before changing A/B state.
                shell("set -eu\n[ \"$(stat -c '%u:%a' /data/adb/hakios/control)\" = '0:700' ]\n"
                        + "[ \"$(sha256sum /data/adb/hakios/control | cut -d' ' -f1)\" = '" + hash + "' ]\n"
                        + "exec /data/adb/hakios/control switch-ios\n");
                runOnUiThread(() -> { setBusy(false); status.setText("已提交切换请求，等待设备重启"); });
            } catch (Exception e) { verifiedProfile = null; fail(e.getMessage()); }
        });
    }
    private void fail(String message) {
        runOnUiThread(() -> { setBusy(false); status.setText("检查未通过，启动槽保持不变"); checks.setText(message); });
    }
    @Override protected void onDestroy() { worker.shutdownNow(); super.onDestroy(); }
}
