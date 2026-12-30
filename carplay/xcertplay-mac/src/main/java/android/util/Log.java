package android.util;

public final class Log {
    public static final int VERBOSE = 2;
    public static final int DEBUG = 3;
    public static final int INFO = 4;
    public static final int WARN = 5;
    public static final int ERROR = 6;
    public static final int ASSERT = 7;

    private static boolean verboseEnabled() {
        return Boolean.getBoolean("xcertplay.verbose");
    }

    private static int print(int level, String levelName, String tag, String msg, Throwable tr) {
        if (level == VERBOSE && !verboseEnabled()) {
            return 0;
        }
        StringBuilder sb = new StringBuilder();
        sb.append('[').append(levelName).append('/').append(tag).append("] ").append(msg);
        if (tr != null) {
            sb.append(": ").append(tr);
        }
        System.out.println(sb.toString());
        if (tr != null) {
            tr.printStackTrace(System.out);
        }
        return 0;
    }

    public static int v(String tag, String msg) { return print(VERBOSE, "V", tag, msg, null); }
    public static int v(String tag, String msg, Throwable tr) { return print(VERBOSE, "V", tag, msg, tr); }
    public static int d(String tag, String msg) { return print(DEBUG, "D", tag, msg, null); }
    public static int d(String tag, String msg, Throwable tr) { return print(DEBUG, "D", tag, msg, tr); }
    public static int i(String tag, String msg) { return print(INFO, "I", tag, msg, null); }
    public static int i(String tag, String msg, Throwable tr) { return print(INFO, "I", tag, msg, tr); }
    public static int w(String tag, String msg) { return print(WARN, "W", tag, msg, null); }
    public static int w(String tag, String msg, Throwable tr) { return print(WARN, "W", tag, msg, tr); }
    public static int w(String tag, Throwable tr) { return print(WARN, "W", tag, tr == null ? "null" : tr.toString(), tr); }
    public static int e(String tag, String msg) { return print(ERROR, "E", tag, msg, null); }
    public static int e(String tag, String msg, Throwable tr) { return print(ERROR, "E", tag, msg, tr); }

    public static boolean isLoggable(String tag, int level) {
        return level >= INFO || verboseEnabled();
    }
}
