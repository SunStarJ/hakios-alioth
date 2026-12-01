package com.hakios.switcher;
import java.util.HashMap;
import java.util.Map;

public class PreflightTest {
    static String hash = new String(new char[64]).replace('\0', 'a');
    static Map<String, String> profile() {
        Map<String, String> p = new HashMap<>();
        p.put("version", "1"); p.put("status", "installed"); p.put("verified_ios_boot", "true");
        p.put("device", "alioth"); p.put("android_slot", "_a"); p.put("ios_slot", "_b");
        for (String k : new String[]{"android_boot_sha256", "ios_boot_sha256", "control_sha256"}) p.put(k, hash);
        return p;
    }
    static Map<String, String> facts() {
        Map<String, String> f = new HashMap<>(profile());
        f.put("uid", "0"); f.put("slot", "_a"); f.put("manifest_mode", "0:600");
        f.put("control_mode", "0:700"); f.put("storage_check", "ok");
        f.put("battery", "80"); f.put("charging", "0"); return f;
    }
    public static void main(String[] args) {
        assert Preflight.evaluate(facts(), profile()).ready;
        assert !Preflight.evaluate(facts(), new HashMap<>()).ready;
        for (String key : new String[]{"device", "slot", "uid", "manifest_mode", "control_mode",
                "storage_check", "android_boot_sha256", "ios_boot_sha256", "control_sha256"}) {
            Map<String, String> f = facts(); f.put(key, "invalid");
            assert !Preflight.evaluate(f, profile()).ready : key;
        }
        for (String key : new String[]{"version", "status", "verified_ios_boot", "android_slot", "ios_slot",
                "android_boot_sha256", "ios_boot_sha256", "control_sha256"}) {
            Map<String, String> p = profile(); p.remove(key);
            assert !Preflight.evaluate(facts(), p).ready : key;
        }
        Map<String, String> p = profile(); p.put("ios_slot", "_a");
        assert !Preflight.evaluate(facts(), p).ready;
        Map<String, String> f = facts(); f.put("battery", "1");
        assert !Preflight.evaluate(f, profile()).ready;
        f.put("charging", "1"); assert Preflight.evaluate(f, profile()).ready;
        f = facts(); f.put("control_mode", "0:777"); assert !Preflight.evaluate(f, profile()).ready;
        System.out.println("PASS: switcher rejects missing, stale and unsafe installation state");
    }
}
