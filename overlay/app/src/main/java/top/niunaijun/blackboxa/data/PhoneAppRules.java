package top.niunaijun.blackboxa.data;

import android.content.Intent;
import android.content.pm.ApplicationInfo;
import android.content.pm.PackageManager;
import android.content.pm.ResolveInfo;

import java.util.HashSet;
import java.util.List;
import java.util.Set;

import top.niunaijun.blackbox.core.GmsCore;

/**
 * Which apps of the phone the list of the "+" button (the "Installed App" screen) offers.
 *
 * <p>The engine's list left out every app that Android calls a system app, which is every app that came
 * with the phone. On most phones that is YouTube, Chrome, Gmail, Maps, Photos and Drive too, even after
 * they were updated from Play Store, so they could not even be found with the search box. Now:
 * <ul>
 *   <li>an app the person installed is offered, as before;</li>
 *   <li>an app that came with the phone is offered if it has an icon in the launcher (something a person
 *       opens), unless it is a part of Google Play services and Play Store that the "Google services"
 *       switch installs and manages, or one of the phone's own core parts (Settings, the system UI, the
 *       phone and package installer apps...), which would take over the phone's own screens inside the
 *       container.</li>
 * </ul>
 * The decision is apart from the list code so that it can be checked on a computer.
 */
public final class PhoneAppRules {
    private PhoneAppRules() {
    }

    /** Parts of the phone itself: never offered, even though some of them have a launcher icon. */
    private static final String[] CORE_NAMES = {
            "android",
            "com.android.settings",
            "com.android.systemui",
            "com.android.phone",
            "com.android.shell",
            "com.android.packageinstaller",
            "com.google.android.packageinstaller",
            "com.android.permissioncontroller",
            "com.google.android.permissioncontroller",
    };

    /** Groups of parts of the phone itself (every name that starts with one of these). */
    private static final String[] CORE_PREFIXES = {
            "com.android.providers.",
            "com.android.server.",
    };

    /** The names of the packages that have an icon in the phone's launcher; one question for all of them. */
    public static Set<String> launcherPackages(PackageManager packageManager) {
        Set<String> names = new HashSet<String>();
        try {
            Intent launcher = new Intent(Intent.ACTION_MAIN);
            launcher.addCategory(Intent.CATEGORY_LAUNCHER);
            List<ResolveInfo> found = packageManager.queryIntentActivities(launcher, 0);
            if (found != null) {
                for (ResolveInfo info : found) {
                    if (info != null && info.activityInfo != null && info.activityInfo.packageName != null) {
                        names.add(info.activityInfo.packageName);
                    }
                }
            }
        } catch (Throwable ignored) {
            // Without the answer only the apps the person installed are offered, as before.
        }
        return names;
    }

    /** True for an app that came with the phone (Android's "system app" flag, also set after an update). */
    public static boolean isPreinstalled(int applicationFlags) {
        return (applicationFlags & ApplicationInfo.FLAG_SYSTEM) != 0;
    }

    /** Whether the list offers this app. */
    public static boolean wanted(int applicationFlags, String packageName, Set<String> launcherPackages) {
        if (!isPreinstalled(applicationFlags)) {
            return true;
        }
        if (packageName == null || launcherPackages == null || !launcherPackages.contains(packageName)) {
            return false;
        }
        return !isCore(packageName) && !GmsCore.isGoogleAppOrService(packageName);
    }

    /** A part of the phone itself, which the container must not hold a copy of. */
    static boolean isCore(String packageName) {
        for (String name : CORE_NAMES) {
            if (name.equals(packageName)) {
                return true;
            }
        }
        for (String prefix : CORE_PREFIXES) {
            if (packageName.startsWith(prefix)) {
                return true;
            }
        }
        return false;
    }
}
