#!/usr/bin/env python3
"""Apply the BG App Runner overlay onto a checkout of the NewBlackbox engine.

Usage: apply_overlay.py <path-to-engine-checkout>

It copies overlay/app/** into the engine's app module and patches the app manifest:
  - adds the permissions the keep-alive service needs
  - makes RunnerActivity the launcher (WelcomeActivity stays reachable from it)
  - registers KeepAliveService
It fails loudly if an expected anchor is missing, so a changed upstream is noticed early.
"""
import shutil
import sys
from pathlib import Path

PERMISSIONS = [
    "android.permission.FOREGROUND_SERVICE",
    "android.permission.WAKE_LOCK",
    "android.permission.REQUEST_IGNORE_BATTERY_OPTIMIZATIONS",
    "android.permission.POST_NOTIFICATIONS",
    "android.permission.SYSTEM_ALERT_WINDOW",
]

LAUNCHER_CATEGORY = '<category android:name="android.intent.category.LAUNCHER" />'

COMPONENTS = """
        <activity
            android:name="top.niunaijun.blackboxa.runner.RunnerActivity"
            android:label="BG App Runner"
            android:exported="true"
            android:theme="@style/RunnerTheme">
            <intent-filter>
                <action android:name="android.intent.action.MAIN" />
                <category android:name="android.intent.category.LAUNCHER" />
            </intent-filter>
        </activity>

        <activity
            android:name="top.niunaijun.blackboxa.runner.AuthRedirectActivity"
            android:label="Continue in BG App Runner"
            android:exported="true"
            android:excludeFromRecents="true"
            android:launchMode="singleTask"
            android:theme="@android:style/Theme.Translucent.NoTitleBar">
            <intent-filter>
                <action android:name="android.intent.action.VIEW" />
                <category android:name="android.intent.category.DEFAULT" />
                <category android:name="android.intent.category.BROWSABLE" />
                <data android:scheme="ms-xal-0000000048183522" />
            </intent-filter>
        </activity>

        <activity
            android:name="top.niunaijun.blackboxa.runner.OpenWithActivity"
            android:label="Open in BG App Runner"
            android:exported="true"
            android:excludeFromRecents="true"
            android:theme="@android:style/Theme.Translucent.NoTitleBar">
            <intent-filter>
                <action android:name="android.intent.action.VIEW" />
                <category android:name="android.intent.category.DEFAULT" />
                <data android:scheme="content" />
                <data android:scheme="file" />
                <data android:mimeType="*/*" />
            </intent-filter>
        </activity>

        <provider
            android:name="top.niunaijun.blackboxa.runner.OpenWithProvider"
            android:authorities="${applicationId}.openwith"
            android:exported="false" />

        <service
            android:name="top.niunaijun.blackboxa.runner.KeepAliveService"
            android:exported="false" />

        <service
            android:name="top.niunaijun.blackboxa.runner.FloatingButtonService"
            android:exported="false" />
"""

# One keep-alive service per virtual-app stub process (the engine ships ":p0" to ":p49").
COMPONENTS += "".join(
    f"""
        <service
            android:name="top.niunaijun.blackboxa.runner.GuestKeepService$P{i}"
            android:exported="false"
            android:process=":p{i}" />
"""
    for i in range(50)
)


def fail(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)
    sys.exit(1)


# ---------------------------------------------------------------------------------------------
# Engine source patches
#
# Fix: apps crashed on launch when BG App Runner runs in a secondary Android user (for example
# Xiaomi "Second space", work profiles, or user 10). The engine told guest apps that their uid was
# just an app id such as 10231, which Android reads as user 0. Every user-aware system call made
# for the guest (isUserUnlocked, queryIntentActivities, ...) then targeted user 0 and was refused
# with "requires INTERACT_ACROSS_USERS". Guests now see the real host user plus their own app id.
# On the primary user (0) the value is identical to before, so nothing changes there.
# ---------------------------------------------------------------------------------------------

ENGINE_ROOT = Path("Bcore/src/main/java/top/niunaijun/blackbox")

VISIBLE_UID_HELPERS = """    public static int getBAppId() {
        return BUserHandle.getAppId(getBUid());
    }

    /**
     * The uid a guest app sees from Os.getuid(): the real host user plus the guest's app id.
     * On the primary user this equals the app id. In a secondary user (for example user 10) it
     * keeps Android's user-aware calls on that user instead of user 0.
     */
    public static int getVisibleUid() {
        return BlackBoxCore.getHostUserId() * BUserHandle.PER_USER_RANGE + getBAppId();
    }

    /** True for the uid returned by getVisibleUid() when the host is not on the primary user. */
    public static boolean isVisibleUid(int uid) {
        return BlackBoxCore.getHostUserId() != 0 && uid == getVisibleUid();
    }
"""

# (file, old text, new text, expected number of occurrences of old text)
ENGINE_PATCHES = [
    (
        "app/BActivityThread.java",
        """    public static int getBAppId() {
        return BUserHandle.getAppId(getBUid());
    }
""",
        VISIBLE_UID_HELPERS,
        1,
    ),
    (
        "fake/service/libcore/OsStub.java",
        "            return BActivityThread.getBAppId();",
        "            return BActivityThread.getVisibleUid();",
        1,
    ),
    (
        "fake/service/base/UidMethodProxy.java",
        "        if (uid == BActivityThread.getBUid()) {",
        "        if (uid == BActivityThread.getBUid() || BActivityThread.isVisibleUid(uid)) {",
        1,
    ),
    (
        "utils/MethodParameterUtils.java",
        "if (uid == BlackBoxCore.getBUid()) {",
        "if (uid == BlackBoxCore.getBUid() || top.niunaijun.blackbox.app.BActivityThread.isVisibleUid(uid)) {",
        2,
    ),
    (
        "fake/service/IPackageManagerProxy.java",
        "            if (uid == BlackBoxCore.getHostUid()) {\n                args[0] = BActivityThread.getBUid();",
        "            if (uid == BlackBoxCore.getHostUid() || BActivityThread.isVisibleUid(uid)) {\n                args[0] = BActivityThread.getBUid();",
        1,
    ),
]


# Second set of patches: keep-alive support for virtual-app processes.
#  - handleCreateService used to swallow every service created inside a virtual-app process. The
#    host's own GuestKeepService (bound with BIND_IMPORTANT) must really be created there.
#  - StayActive drops pause/stop messages while the BG button flag is set.
KEEP_PATCH_MARKER = "StayActive.holdIfNeeded"
KEEP_PATCHES = [
    (
        # Android 13 and newer: the engine's new-intent delivery only knows Android 12 and older
        # entry points, so a running virtual app never received the file or sign-in link.
        "app/BActivityThread.java",
        """            } else if (BRActivityThreadQ.get(mainThread)._check_handleNewIntent(null, null) != null) {
                BRActivityThreadQ.get(mainThread).handleNewIntent(token, Collections.singletonList(newIntent));
            }""",
        """            } else if (BRActivityThreadQ.get(mainThread)._check_handleNewIntent(null, null) != null) {
                BRActivityThreadQ.get(mainThread).handleNewIntent(token, Collections.singletonList(newIntent));
            } else {
                top.niunaijun.blackbox.fake.service.NewIntentCompat.deliver(mainThread, token, newIntent);
            }""",
        1,
    ),
    (
        # Leave a trace in the debug log of what is delivered to a running virtual app.
        "core/system/am/ActivityStack.java",
        """            activityRecord.processRecord.bActivityThread.handleNewIntent(activityRecord.token, intent);""",
        """            Log.d(TAG, "OpenWith: new intent for running " + activityRecord.component + " ("
                    + top.niunaijun.blackbox.fake.service.NewIntentCompat.describe(intent) + ")");
            activityRecord.processRecord.bActivityThread.handleNewIntent(activityRecord.token, intent);""",
        1,
    ),
    (
        # ... and of what a freshly started virtual app is launched with.
        "fake/service/HCallbackProxy.java",
        """        ActivityInfo activityInfo = stubRecord.mActivityInfo;
        if (activityInfo != null) {
            if (BActivityThread.getAppConfig() == null) {""",
        """        ActivityInfo activityInfo = stubRecord.mActivityInfo;
        if (activityInfo != null) {
            Slog.d(TAG, "OpenWith: launching " + activityInfo.name + " ("
                    + top.niunaijun.blackbox.fake.service.NewIntentCompat.describe(stubRecord.mTarget) + ")");
            if (BActivityThread.getAppConfig() == null) {""",
        1,
    ),
    (
        # The engine ships with a built-in "send logs" feature that uploads the whole log of this
        # app (and crash reports, automatically) to a server run by the engine's author. Nobody
        # asked for that and logs can hold sign-in links, so it is switched off: with no chat id
        # configured the upload code returns before doing anything.
        "app/configuration/ClientConfiguration.java",
        'return "-1003719573856";',
        'return ""; // log uploads to a third-party server are switched off',
        1,
    ),
    (
        # The engine replaces Android's crash handler inside every virtual app with one that only
        # writes a file, so the error that killed an app never reaches the log. Print it as well
        # (tag BlackBoxCrash), so "Copy debug log" and any logcat capture show what went wrong.
        "utils/CrashMonitor.java",
        """    public static void handleCrash(String crashType, Thread thread, Throwable throwable) {
        try {
            sTotalCrashes.incrementAndGet();""",
        """    public static void handleCrash(String crashType, Thread thread, Throwable throwable) {
        try {
            android.util.Log.e("BlackBoxCrash", crashType + " in thread "
                    + (thread != null ? thread.getName() : "?") + ": " + throwable, throwable);
            sTotalCrashes.incrementAndGet();""",
        1,
    ),
    (
        # Instagram closed about ten seconds after it started: it asks Android's Credential Manager
        # for saved logins, Android refuses the call from inside the container with a SecurityException
        # and Instagram does not handle that. ICredentialManagerProxy answers "no saved logins" instead.
        "fake/hook/HookManager.java",
        """                addInjector(new ISensitiveContentProtectionManagerProxy());
""",
        """                addInjector(new ISensitiveContentProtectionManagerProxy());
                if (android.os.Build.VERSION.SDK_INT >= 34) {
                    addInjector(new top.niunaijun.blackbox.fake.service.ICredentialManagerProxy());
                }
""",
        1,
    ),
    (
        # Google sign-in from any space except space 0 died at once. The engine's account service
        # keeps one record per space but never writes the space number into it, so every record
        # said "space 0". Sign-in then looked for Google's sign-in service in space 0, found nothing
        # there (Play Store and Google services live in the space the user chose), fell back to a
        # plain Android bind that Android refuses, and the exception killed the app that asked.
        # Records saved by older builds carry the wrong number too, so it is set on every lookup.
        "core/system/accounts/BAccountManagerService.java",
        """                mUserAccountsMap.put(userId, bUserAccounts);
            }
            return mUserAccountsMap.get(userId);""",
        """                mUserAccountsMap.put(userId, bUserAccounts);
            }
            bUserAccounts.userId = userId;
            return bUserAccounts;""",
        1,
    ),
    (
        # Installing any app made the account service forget every other app's sign-in service
        # (it rebuilt the list from the new app alone), so adding Play Store after Google services
        # removed Google sign-in until the next restart. Rebuild the whole list instead.
        "core/system/accounts/BAccountManagerService.java",
        """    public void onPackageInstalled(String packageName, int userId) {
        loadAuthenticatorCache(packageName);""",
        """    public void onPackageInstalled(String packageName, int userId) {
        loadAuthenticatorCache(null);""",
        1,
    ),
    (
        # Say in the log which sign-in service is used for which space, and when there is none.
        "core/system/accounts/BAccountManagerService.java",
        """            AuthenticatorInfo authenticatorInfo = mAuthenticatorCache.authenticators.get(authenticatorType);
""",
        """            AuthenticatorInfo authenticatorInfo = mAuthenticatorCache.authenticators.get(authenticatorType);
            if (authenticatorInfo == null) {
                Log.w("BlackBoxAccounts", "no sign-in service is installed for account type " + authenticatorType
                        + " (space " + mAccounts.userId + ")");
            } else {
                Log.i("BlackBoxAccounts", "sign-in service for " + authenticatorType + ": "
                        + authenticatorInfo.serviceInfo.packageName + "/" + authenticatorInfo.serviceInfo.name
                        + " in space " + mAccounts.userId);
            }
""",
        1,
    ),
    (
        # If Android still refuses to connect to the sign-in service (for example Google services
        # are installed in another space), tell the app that sign-in failed instead of letting the
        # exception travel back and close it. The reason is kept (mBindProblem) so the sign-in box can
        # name it, and a connection that is slow to start is logged after 15 s.
        "core/system/accounts/BAccountManagerService.java",
        """            if (!mContext.bindService(intent, this, flags)) {
                if (Log.isLoggable(TAG, Log.VERBOSE)) {
                    Log.v(TAG, "bindService to " + componentName + " failed");
                }
                return false;
            }

            return true;""",
        """            mAuthPackage = authenticatorInfo.serviceInfo.packageName;
            mAuthProcess = authenticatorInfo.serviceInfo.processName;
            boolean bound = false;
            try {
                bound = mContext.bindService(intent, this, flags);
            } catch (SecurityException e) {
                mBindProblem = "Android refused the connection to " + componentName.flattenToShortString()
                        + ": " + e.getMessage();
                Log.e("BlackBoxAccounts", "cannot connect to " + componentName.flattenToShortString()
                        + " for space " + mAccounts.userId
                        + " (is Google Play services installed in this space?): " + e.getMessage());
            }
            if (!bound) {
                if (mBindProblem == null) {
                    mBindProblem = "Android would not start " + componentName.flattenToShortString()
                            + " (it declined the connection)";
                }
                Log.w("BlackBoxAccounts", "bindService to " + componentName.flattenToShortString()
                        + " returned false (space " + mAccounts.userId + ")");
                if (Log.isLoggable(TAG, Log.VERBOSE)) {
                    Log.v(TAG, "bindService to " + componentName + " failed");
                }
                return false;
            }

            Log.i("BlackBoxAccounts", "waiting for " + componentName.flattenToShortString()
                    + " to start (space " + mAccounts.userId + ")");
            final String waitingFor = componentName.flattenToShortString();
            mHandler.postDelayed(new Runnable() {
                @Override
                public void run() {
                    if (mAuthenticator == null && mResponse != null) {
                        Log.w("BlackBoxAccounts", "still not connected to " + waitingFor
                                + " after 15 s (space " + mAccounts.userId + ")");
                    }
                }
            }, 15000);

            return true;""",
        1,
    ),
    (
        # GTA San Andreas closed right after its loading bar: it writes its first file into its own
        # folder on "phone storage" (Android/data/<package>/files), the folder did not exist, the
        # game does not check that and crashed (CColAccel::endCache). On a real phone Android creates
        # these folders; inside the container nobody did, and File.mkdirs() could not build them
        # through the path rewrite either. Create the usual folders before the rewrite is switched on.
        "core/IOCore.java",
        """                File external = BEnvironment.getExternalUserDir(BlackBoxCore.getUserId());
""",
        """                File external = BEnvironment.getExternalUserDir(BlackBoxCore.getUserId());
                top.niunaijun.blackbox.core.env.ExternalFolders.prepare(external, packageName);
""",
        1,
    ),
    (
        # The engine answered Android's "create this folder on phone storage" request (StorageManager
        # .mkdirs, which getExternalFilesDir() falls back to) with a plain "ok" and created nothing.
        # Build the folder in the container's copy of the storage instead.
        "fake/service/IStorageManagerProxy.java",
        """    @ProxyMethod("mkdirs")
    public static class mkdirs extends MethodHook {
        @Override
        protected Object hook(Object who, Method method, Object[] args) throws Throwable {
            return 0;""",
        """    @ProxyMethod("mkdirs")
    public static class mkdirs extends MethodHook {
        @Override
        protected Object hook(Object who, Method method, Object[] args) throws Throwable {
            try {
                if (args != null && args.length > 0 && args[args.length - 1] instanceof String) {
                    String real = top.niunaijun.blackbox.core.IOCore.get()
                            .redirectPath((String) args[args.length - 1]);
                    if (real != null && !real.isEmpty()) {
                        top.niunaijun.blackbox.utils.FileUtils.mkdirs(real);
                    }
                }
            } catch (Throwable ignored) {
                // the call itself must never fail
            }
            return 0;""",
        1,
    ),
    (
        # Say in the log what the sign-in service of a space answers, step by step (tag
        # BlackBoxAccounts), so a failed Google sign-in shows where it stopped. Only the names of the
        # entries are logged, never their values.
        "core/system/accounts/BAccountManagerService.java",
        """        public void onServiceConnected(ComponentName name, IBinder service) {
            mAuthenticator = IAccountAuthenticator.Stub.asInterface(service);""",
        """        public void onServiceConnected(ComponentName name, IBinder service) {
            Log.i("BlackBoxAccounts", "connected to the sign-in service " + name + " (space " + mAccounts.userId + ")"
                    + top.niunaijun.blackbox.fake.frameworks.AuthenticatorTap.whereIs(mAuthPackage, mAuthProcess, mAccounts.userId));
            mAuthenticator = IAccountAuthenticator.Stub.asInterface(service);""",
        1,
    ),
    (
        "core/system/accounts/BAccountManagerService.java",
        """        public void onServiceDisconnected(ComponentName name) {
            mAuthenticator = null;""",
        """        public void onServiceDisconnected(ComponentName name) {
            Log.w("BlackBoxAccounts", "the sign-in service " + name + " disconnected (space " + mAccounts.userId + ")");
            mAuthenticator = null;""",
        1,
    ),
    (
        "core/system/accounts/BAccountManagerService.java",
        """                mAuthenticator.addAccount(this, mAccountType, authTokenType, requiredFeatures,
                        options);""",
        """                Log.i("BlackBoxAccounts", "asking the sign-in service to add a " + mAccountType
                        + " account (space " + mAccounts.userId + ")");
                mAuthenticator.addAccount(this, mAccountType, authTokenType, requiredFeatures,
                        options);""",
        1,
    ),
    (
        "core/system/accounts/BAccountManagerService.java",
        """        public void onResult(Bundle result) {
            mNumResults++;
            Intent intent = null;""",
        """        public void onResult(Bundle result) {
            Log.i("BlackBoxAccounts", "the sign-in service answered with "
                    + (result == null ? "nothing" : String.valueOf(result.keySet()))
                    + " (space " + mAccounts.userId + ")");
            mNumResults++;
            Intent intent = null;""",
        1,
    ),
    (
        "core/system/accounts/BAccountManagerService.java",
        """                ResolveInfo resolveInfo = mPms.resolveActivity(intent, 0, null, mAccounts.userId);
                if (resolveInfo == null) {
                    return false;
                }""",
        """                ResolveInfo resolveInfo = mPms.resolveActivity(intent, 0, null, mAccounts.userId);
                if (resolveInfo == null) {
                    Log.w("BlackBoxAccounts", "the sign-in screen " + intent.getComponent() + " / "
                            + intent.getAction() + " is not installed in space " + mAccounts.userId);
                    return false;
                }""",
        1,
    ),
    (
        "core/system/accounts/BAccountManagerService.java",
        """        public void onError(int errorCode, String errorMessage) {
            mNumErrors++;""",
        """        public void onError(int errorCode, String errorMessage) {
            Log.w("BlackBoxAccounts", "sign-in error " + errorCode + ": " + errorMessage
                    + " (space " + mAccounts.userId + ")");
            mNumErrors++;""",
        1,
    ),
    (
        # An account nobody set a per-app visibility for counted as "hidden from every app", so the
        # calls that filter by visibility (getAccountsByFeatures, getAccountByTypeAndFeatures, the
        # "for package" lookups that Google services use) returned no accounts at all, even right
        # after a successful sign-in. Android treats such an account as visible; so does this.
        "core/system/accounts/BAccountManagerService.java",
        """        if (AccountManager.VISIBILITY_UNDEFINED != visibility) {
            return visibility;
        }
        return AccountManager.VISIBILITY_NOT_VISIBLE;""",
        """        if (AccountManager.VISIBILITY_UNDEFINED != visibility) {
            return visibility;
        }
        return AccountManager.VISIBILITY_USER_MANAGED_VISIBLE;""",
        1,
    ),
    (
        "core/system/accounts/BAccountManagerService.java",
        """                Integer visibility = account.visibility.get(packageName);
                if (visibility != null && visibility == AccountManager.VISIBILITY_VISIBLE) {""",
        """                Integer visibility = account.visibility.get(packageName);
                if (visibility == null || visibility == AccountManager.VISIBILITY_VISIBLE
                        || visibility == AccountManager.VISIBILITY_USER_MANAGED_VISIBLE) {""",
        1,
    ),
    (
        "core/system/accounts/BAccountManagerService.java",
        """                    Integer visibility = account.visibility.get(packageName);
                    if (visibility != null && visibility == AccountManager.VISIBILITY_VISIBLE) {""",
        """                    Integer visibility = account.visibility.get(packageName);
                    if (visibility == null || visibility == AccountManager.VISIBILITY_VISIBLE
                            || visibility == AccountManager.VISIBILITY_USER_MANAGED_VISIBLE) {""",
        1,
    ),
    (
        # A failed connection to Google's sign-in service used to end as the one word "bind failure",
        # whatever the reason. Keep the reason (no service in this space, Android refused, Android
        # declined) so the sign-in box can name it, and log when the service is slow to start.
        "core/system/accounts/BAccountManagerService.java",
        """        IAccountAuthenticator mAuthenticator = null;""",
        """        IAccountAuthenticator mAuthenticator = null;

        /** Why the sign-in service could not be reached, in words the person can read. */
        String mBindProblem = null;

        /** Package and process of the sign-in service this session connects to (for the log). */
        String mAuthPackage = null;
        String mAuthProcess = null;""",
        1,
    ),
    (
        "core/system/accounts/BAccountManagerService.java",
        """onError(AccountManager.ERROR_CODE_REMOTE_EXCEPTION, "bind failure");""",
        """onError(AccountManager.ERROR_CODE_REMOTE_EXCEPTION,
                        mBindProblem != null ? mBindProblem : "bind failure");""",
        1,
    ),
    (
        "core/system/accounts/BAccountManagerService.java",
        """            if (authenticatorInfo == null) {
                if (Log.isLoggable(TAG, Log.VERBOSE)) {
                    Log.v(TAG, "there is no authenticator for " + authenticatorType""",
        """            if (authenticatorInfo == null) {
                mBindProblem = "no sign-in service for " + authenticatorType + " in space " + mAccounts.userId;
                if (Log.isLoggable(TAG, Log.VERBOSE)) {
                    Log.v(TAG, "there is no authenticator for " + authenticatorType""",
        1,
    ),
    (
        # Android adds who is asking (user id and process id of the caller) to the options of an
        # "add account" request before it reaches the sign-in service. This engine added them only
        # for token requests, and Google's service may look at them for an add-account request.
        # The user id is the one the asking virtual app has inside the container (AuthenticatorCaller).
        "core/system/accounts/BAccountManagerService.java",
        """final Bundle options = (optionsIn == null) ? new Bundle() : optionsIn;""",
        """final Bundle options = (optionsIn == null) ? new Bundle() : optionsIn;
        options.putInt(AccountManager.KEY_CALLER_UID, AuthenticatorCaller.uidOfCaller());
        options.putInt(AccountManager.KEY_CALLER_PID, Binder.getCallingPid());""",
        1,
    ),
    (
        # Put the "tap" (see AuthenticatorTap) in front of the sign-in service of Google Play services
        # when it is connected inside a virtual-app process, so a request that fails or hangs in
        # Google's service is written to the log instead of vanishing.
        "app/dispatcher/AppServiceDispatcher.java",
        """            IBinder iBinder = service.onBind(intent);
""",
        """            IBinder iBinder = service.onBind(intent);
            iBinder = top.niunaijun.blackbox.fake.frameworks.AuthenticatorTap.wrap(intent, serviceInfo, iBinder);
""",
        1,
    ),
    (
        # When the app's process is not running yet, the engine starts it and re-queues the launch
        # with a plain "launcher" intent, which throws away what the caller asked for (a file to
        # open, a sign-in return). Keep the original intent instead.
        "fake/service/HCallbackProxy.java",
        "ProxyActivityRecord.saveStub(intent, launchIntentForPackage, stubRecord.mActivityInfo,",
        "ProxyActivityRecord.saveStub(intent, stubRecord.mTarget != null ? stubRecord.mTarget : launchIntentForPackage, stubRecord.mActivityInfo,",
        1,
    ),
    (
        "fake/service/HCallbackProxy.java",
        """                if (msg.what == BRActivityThreadH.get().CREATE_SERVICE()) {
                    return handleCreateService(msg.obj);""",
        """                if (BuildCompat.isPie() && msg.what == BRActivityThreadH.get().EXECUTE_TRANSACTION()
                        && top.niunaijun.blackbox.fake.service.StayActive.holdIfNeeded(msg.obj)) {
                    return true;
                }
                if (msg.what == BRActivityThreadH.get().CREATE_SERVICE()) {
                    return handleCreateService(msg.obj);""",
        1,
    ),
    (
        "fake/service/HCallbackProxy.java",
        """            if (!serviceInfo.name.equals(ProxyManifest.getProxyService(BActivityThread.getAppPid()))""",
        """            if (serviceInfo.name.startsWith("top.niunaijun.blackboxa.runner.")) {
                return false; // the host's own keep-alive service: let Android create it normally
            }
            if (!serviceInfo.name.equals(ProxyManifest.getProxyService(BActivityThread.getAppPid()))""",
        1,
    ),
    (
        "fake/service/ActivityManagerCommonProxy.java",
        """                intent.setData(Uri.parse("package:" + BlackBoxCore.getHostPkg()));
            }

            ResolveInfo resolveInfo = BlackBoxCore.getBPackageManager().resolveActivity(""",
        """                intent.setData(Uri.parse("package:" + BlackBoxCore.getHostPkg()));
            }

            // Web links go to the phone's own browser, not to a virtual app's https filter.
            if (top.niunaijun.blackbox.fake.service.ExternalLinks.isWebLink(intent)) {
                top.niunaijun.blackbox.fake.service.ExternalLinks.protectForTrip(intent);
                return method.invoke(who, args);
            }

            ResolveInfo resolveInfo = BlackBoxCore.getBPackageManager().resolveActivity(""",
        1,
    ),
    (
        "fake/service/IActivityManagerProxy.java",
        """            return method.invoke(who, args);
        }

        int getIntentIndex(Object[] args) {""",
        """            // A container lives in the one Android user it runs in. Apps may not broadcast to "all
            // users" (-1, the copied Google services do) or to another user (user 0 when the container
            // app runs in user 10, which Google Play services also does): Android refuses both with a
            // SecurityException that used to crash the app. The user is always the one this app runs in.
            if (args.length > 0 && args[args.length - 1] instanceof Integer
                    && ((Integer) args[args.length - 1]).intValue() != BlackBoxCore.getHostUserId()) {
                args[args.length - 1] = BlackBoxCore.getHostUserId();
            }
            return method.invoke(who, args);
        }

        int getIntentIndex(Object[] args) {""",
        1,
    ),
    (
        "core/system/am/ActivityStack.java",
        """        return startActivityInSourceTask(intent,
                resolvedType, resultTo, resultWho, requestCode, flags, options, userId, topActivityRecord, activityInfo, launchModeFlags);
    }
""",
        """        if (hasMarker(intent, "bg_runner_from_host")) {
            // Started by BG App Runner itself (Open with, sign-in return): launch from the host
            // instead of through the running app, which Android blocks while that app is hidden.
            return startActivityFromHost(intent, activityInfo, userId, launchModeFlags);
        }
        return startActivityInSourceTask(intent,
                resolvedType, resultTo, resultWho, requestCode, flags, options, userId, topActivityRecord, activityInfo, launchModeFlags);
    }

    private int startActivityFromHost(Intent intent, ActivityInfo activityInfo, int userId, int launchMode) {
        ActivityRecord record = newActivityRecord(intent, activityInfo, null, userId);
        Intent shadow = startActivityProcess(userId, intent, activityInfo, record);
        shadow.setAction(UUID.randomUUID().toString());
        shadow.addFlags(launchMode);
        shadow.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        BlackBoxCore.getContext().startActivity(shadow);
        return 0;
    }

    /**
     * Reads one of BG App Runner's own yes/no markers on an intent: as a category first (cheap, and
     * safe for any intent), then as an extra. Every activity the container's apps start passes
     * through here, so this must never disturb the intent: on Android 12 and older, reading the
     * extras of an intent that holds a class this process does not know (an app's own Parcelable)
     * throws, and leaves the intent without the extras that come after it, although it is still on
     * its way to the app. So the extra is read from a copy, and a copy that cannot be read is simply
     * "not marked".
     */
    private static boolean hasMarker(Intent intent, String marker) {
        try {
            if (intent.hasCategory(marker)) {
                return true;
            }
            return new Intent(intent).getBooleanExtra(marker, false);
        } catch (Throwable t) {
            return false;
        }
    }
""",
        1,
    ),
    (
        "fake/service/IPackageManagerProxy.java",
        """            if (AppSystemEnv.isOpenPackage(packageName)) {
                return method.invoke(who, args);
            }
            return null;""",
        """            if (AppSystemEnv.isOpenPackage(packageName)
                    || top.niunaijun.blackbox.fake.service.ExternalLinks.isBrowserPackage(packageName)) {
                return method.invoke(who, args);
            }
            return null;""",
        2,
    ),
    (
        "fake/service/IActivityManagerProxy.java",
        """                if (ProxyManifest.isProxy((String) auth)) {
                    return method.invoke(who, args);
                }

                if (BuildCompat.isQ()) {
                    args[1] = BlackBoxCore.getHostPkg();""",
        """                if (ProxyManifest.isProxy((String) auth)) {
                    return method.invoke(who, args);
                }

                // BG App Runner's own provider for files handed to container apps ("Open with").
                // The app gets the real provider. The engine's wrapper (ContentProviderDelegate)
                // replaces every text argument of every call with the host's package name, which
                // also overwrites the read/write mode ("r"), so every file open failed.
                if (((String) auth).equals(BlackBoxCore.getHostPkg() + ".openwith")) {
                    if (args.length > 1 && args[1] instanceof String) {
                        args[1] = BlackBoxCore.getHostPkg();
                    }
                    return method.invoke(who, args);
                }

                if (BuildCompat.isQ()) {
                    args[1] = BlackBoxCore.getHostPkg();""",
        1,
    ),
    (
        "fake/service/IAudioServiceProxy.java",
        """    @ProxyMethod("requestAudioFocus")""",
        """    // Lets StayActive mute this virtual app's own players while it is in the background.
    @ProxyMethod("trackPlayer")
    public static class TrackPlayer extends MethodHook {
        @Override
        protected Object hook(Object who, Method method, Object[] args) throws Throwable {
            Object result = method.invoke(who, args);
            top.niunaijun.blackbox.fake.service.StayActive.onTrackPlayer(args);
            return result;
        }
    }

    @ProxyMethod("requestAudioFocus")""",
        1,
    ),
    (
        # Sign-in return: the screen that opened the browser is still waiting for the answer.
        # Look for it first, whatever its launch mode or task says, and hand the answer to it.
        "core/system/am/ActivityStack.java",
        """        Log.d(TAG, "startActivityLocked : " + resolveInfo.activityInfo);
        ActivityInfo activityInfo = resolveInfo.activityInfo;
""",
        """        Log.d(TAG, "startActivityLocked : " + resolveInfo.activityInfo);
        ActivityInfo activityInfo = resolveInfo.activityInfo;
        if (hasMarker(intent, "bg_runner_auth_return")
                && deliverToWaitingActivity(userId, activityInfo, intent)) {
            return 0;
        }
""",
        1,
    ),
    (
        "core/system/am/ActivityStack.java",
        """    private void deliverNewIntentLocked(ActivityRecord activityRecord, Intent intent) {
""",
        """    /**
     * The browser sent the user back after signing in. The screen that opened the browser is still
     * waiting for the answer, so the answer goes to that running screen, whatever its launch mode
     * says, and only then is its task brought back (the order Android uses). Returns false when no
     * such screen is running, so the normal start-up path takes over.
     */
    private boolean deliverToWaitingActivity(int userId, ActivityInfo activityInfo, Intent intent) {
        try {
            ComponentName name = ComponentUtils.toComponentName(activityInfo);
            ActivityRecord waiting = null;
            synchronized (mTasks) {
                for (TaskRecord task : mTasks.values()) {
                    if (task.userId != userId) {
                        continue;
                    }
                    for (ActivityRecord activity : task.activities) {
                        if (!activity.finished && activity.token != null && name.equals(activity.component)
                                && activity.processRecord != null
                                && activity.processRecord.bActivityThread != null
                                && activity.processRecord.bActivityThread.asBinder().isBinderAlive()) {
                            waiting = activity;
                        }
                    }
                }
            }
            if (waiting == null) {
                Log.d(TAG, "OpenWith: no running " + name.flattenToShortString()
                        + " is waiting for the sign-in result, starting it instead");
                return false;
            }
            Intent answer = new Intent(intent);
            answer.removeExtra("bg_runner_from_host");
            answer.removeExtra("bg_runner_auth_return");
            // the browser's own intent names no app and no screen
            answer.setComponent(null);
            answer.setPackage(null);
            Log.d(TAG, "OpenWith: the sign-in result goes to the running " + name.flattenToShortString());
            deliverNewIntentLocked(waiting, answer);
            try {
                if (waiting.task != null) {
                    mAms.moveTaskToFront(waiting.task.id, 0);
                }
            } catch (Throwable t) {
                // the answer is already delivered, so it must not be started a second time
                Log.w(TAG, "OpenWith: could not bring the app to the front", t);
            }
            return true;
        } catch (Throwable t) {
            Log.w(TAG, "OpenWith: could not hand the sign-in result to the running screen", t);
            return false;
        }
    }

    private void deliverNewIntentLocked(ActivityRecord activityRecord, Intent intent) {
""",
        1,
    ),
    (
        # Bring the task to the front only AFTER the app has been given its new intent, as Android
        # does. The engine did it first, so a screen waiting for a browser sign-in came back
        # without an answer, which it treats as "cancelled".
        "core/system/am/ActivityStack.java",
        """        mAms.moveTaskToFront(taskRecord.id, 0);
""",
        """        final int bgFrontTaskId = taskRecord.id; // shown after the new intent is delivered, see below
""",
        1,
    ),
    (
        "core/system/am/ActivityStack.java",
        """        if (startTaskToFront)
            return 0;
""",
        """        if (startTaskToFront) {
            mAms.moveTaskToFront(bgFrontTaskId, 0);
            return 0;
        }
""",
        1,
    ),
    (
        "core/system/am/ActivityStack.java",
        """            deliverNewIntentLocked(newIntentRecord, intent);
            return 0;
        } else if (ignore) {
            return 0;
        }
""",
        """            deliverNewIntentLocked(newIntentRecord, intent);
            mAms.moveTaskToFront(newIntentRecord.task != null ? newIntentRecord.task.id : bgFrontTaskId, 0);
            return 0;
        } else if (ignore) {
            mAms.moveTaskToFront(bgFrontTaskId, 0);
            return 0;
        }
        mAms.moveTaskToFront(bgFrontTaskId, 0);
""",
        1,
    ),
    (
        # Google Play services only accepts an app when the Play Store it finds carries Google's
        # signing certificate (log line: "requires Google Play Store, but its signature is invalid").
        # The engine answered every question about the Play Store with a made-up record that has no
        # signature at all, so Google sign-in, Instagram and every app that uses Play services were
        # refused. Hand out a real record instead: the copy installed in this space, or else the
        # phone's own.
        "fake/service/IPackageManagerProxy.java",
        """            if ("com.android.vending".equals(packageName)) {
                return createFakeGooglePlayServicesPackageInfo();
            }""",
        """            if ("com.android.vending".equals(packageName)) {
                PackageInfo playStore = BlackBoxCore.getBPackageManager().getPackageInfo(packageName, flags, BlackBoxCore.getUserId());
                if (playStore != null) {
                    return playStore;
                }
                return method.invoke(who, args);
            }""",
        1,
    ),
    (
        # GTA San Andreas still crashed right after loading. The paths an app uses on "phone storage"
        # come from Android's list of storage volumes, which the container rewrites to point at its
        # own folder. On a phone where BG App Runner is not on the first user (user 10, Second space)
        # that rewrite never happened (see BStorageManagerService), so the game was given the phone's
        # real, protected folder, which its native code cannot write to. If the container's service
        # cannot answer for any reason, ask Android here and rewrite the answer in this process.
        "fake/service/IStorageManagerProxy.java",
        """                StorageVolume[] volumeList = BlackBoxCore.getBStorageManager().getVolumeList(BActivityThread.getBUid(), null, 0, BActivityThread.getUserId());
                if (volumeList == null) {
                    return method.invoke(who, args);
                }
                return volumeList;""",
        """                StorageVolume[] volumeList = BlackBoxCore.getBStorageManager().getVolumeList(BActivityThread.getBUid(), null, 0, BActivityThread.getUserId());
                if (volumeList == null || volumeList.length == 0) {
                    return top.niunaijun.blackbox.core.env.ExternalVolumes.redirect(method.invoke(who, args), BActivityThread.getUserId());
                }
                return volumeList;""",
        1,
    ),
    (
        "fake/service/IStorageManagerProxy.java",
        """                StorageVolume[] volumeList = BlackBoxCore.getBStorageManager().getVolumeList(uid, packageName, flags, BActivityThread.getUserId());
                if (volumeList == null) {
                    return method.invoke(who, args);
                }
                return volumeList;
            } catch (Throwable t) {
                return method.invoke(who, args);
            }""",
        """                StorageVolume[] volumeList = BlackBoxCore.getBStorageManager().getVolumeList(uid, packageName, flags, BActivityThread.getUserId());
                if (volumeList == null || volumeList.length == 0) {
                    return top.niunaijun.blackbox.core.env.ExternalVolumes.redirect(method.invoke(who, args), BActivityThread.getUserId());
                }
                return volumeList;
            } catch (Throwable t) {
                return top.niunaijun.blackbox.core.env.ExternalVolumes.redirect(method.invoke(who, args), BActivityThread.getUserId());
            }""",
        1,
    ),
    (
        # Google sign-in on Android 15: "Access denied, requires: android.permission.ACCOUNT_MANAGER".
        # Google's sign-in service only takes requests from a caller that holds ACCOUNT_MANAGER, and
        # asks Android whether the container's account service does. The hook above answers yes, but
        # Android 15 asks with a second, device-aware method,
        # checkPermissionForDevice(permission, pid, uid, deviceId), which nothing here covered, so the
        # real system answered no and every sign-in request was refused. Answer that one permission
        # the same way the older method does. Android 14 and older never call the new method (it does
        # not exist there), so nothing changes on them; every other permission is passed on untouched.
        "fake/service/IActivityManagerProxy.java",
        """    @ProxyMethod("checkUriPermission")""",
        """    @ProxyMethod("checkPermissionForDevice")
    public static class checkPermissionForDevice extends MethodHook {
        private static int sLogged = 0;

        @Override
        protected Object hook(Object who, Method method, Object[] args) throws Throwable {
            if (args != null && args.length > 0 && Manifest.permission.ACCOUNT_MANAGER.equals(args[0])) {
                if (sLogged < 5) {
                    sLogged++;
                    Log.i("BlackBoxAccounts", "permission check for ACCOUNT_MANAGER (device-aware): granted");
                }
                return PackageManager.PERMISSION_GRANTED;
            }
            try {
                return method.invoke(who, args);
            } catch (java.lang.reflect.InvocationTargetException e) {
                throw e.getCause() != null ? e.getCause() : e;
            }
        }
    }

    @ProxyMethod("checkUriPermission")""",
        1,
    ),
    (
        # Second layer for the same problem, in case the permission check takes a way that is not
        # hooked: Google's sign-in service tap (AuthenticatorTap) runs a refused request again with
        # the system as the caller, which holds every permission. While that retry runs on its
        # thread, report the system as the caller of this thread. Every other lookup pays one
        # comparison.
        "core/NativeCore.java",
        """    public static int getCallingUid(int origCallingUid) {
""",
        """    public static int getCallingUid(int origCallingUid) {
        int forcedUid = top.niunaijun.blackbox.fake.frameworks.AuthenticatorTap.forcedCallingUid();
        if (forcedUid >= 0) {
            return forcedUid;
        }
""",
        1,
    ),
    (
        # Google sign-in on Android 15, the refusal after the permission one: Google's sign-in
        # service reads its "application restrictions" (a managed-phone setting) before it builds the
        # sign-in screen, and the real system answered "Only system may: get application restrictions
        # for other user/app com.google.android.gms", so every request ended as "addAccount failed".
        # The hook above covers getApplicationRestrictions(packageName), which is what older Android
        # calls; Android 15's UserManager calls getApplicationRestrictionsForUser(packageName, userId),
        # which went to the system with the container app's package and the container's user, and the
        # system only answers that for the caller's own package and user. Ask the same way the hook
        # above does (as this app, in the user this app really runs in), and if the system still
        # refuses, say there are no restrictions, which is the answer of a phone nobody manages.
        "fake/service/IUserManagerProxy.java",
        """    @ProxyMethod("getProfileParent")""",
        """    @ProxyMethod("getApplicationRestrictionsForUser")
    public static class GetApplicationRestrictionsForUser extends MethodHook {
        @Override
        protected Object hook(Object who, Method method, Object[] args) throws Throwable {
            try {
                if (args != null && args.length >= 2 && args[0] instanceof String && args[1] instanceof Integer) {
                    args[0] = BlackBoxCore.getHostPkg();
                    args[1] = BlackBoxCore.getHostUid() / 100000;
                }
                return method.invoke(who, args);
            } catch (Throwable e) {
                Throwable cause = e.getCause() != null ? e.getCause() : e;
                android.util.Log.w("BlackBoxAccounts", "application restrictions: the system refused (" + cause
                        + "), answering with none");
                return new android.os.Bundle();
            }
        }
    }

    @ProxyMethod("getProfileParent")""",
        1,
    ),
    (
        # Google sign-in on a phone whose container app runs in a second Android user (a second
        # space, a work profile, user 10): see LoadedApkRegistry. The engine tells Android that a
        # virtual app's uid is only its app id (user 0), so Android never keeps the app's code
        # ("LoadedApk") of a process that runs in another user. Services were then created with a
        # context that had no Application, and screens were launched on a second copy of the code.
        # Step 1: file the LoadedApk the engine built for the app under its package name.
        "app/BActivityThread.java",
        """        Object loadedApk = BRContextImpl.get(packageContext).mPackageInfo();
""",
        """        Object loadedApk = BRContextImpl.get(packageContext).mPackageInfo();
        top.niunaijun.blackbox.fake.service.LoadedApkRegistry.register(packageName, loadedApk, applicationInfo);
""",
        1,
    ),
    (
        # Step 2: when a screen is launched, hand Android the screen's info with the uid in this
        # process's user, so the lookup of the app's code is not rejected as "different user" and
        # finds the LoadedApk of step 1 (Android 13 and newer, and Android 9 to 11; Android 12 sets
        # the code on the launch record itself).
        "fake/service/HCallbackProxy.java",
        """                launchActivityItemContext._set_mIntent(stubRecord.mTarget);
                launchActivityItemContext._set_mInfo(activityInfo);
""",
        """                launchActivityItemContext._set_mIntent(stubRecord.mTarget);
                launchActivityItemContext._set_mInfo(
                        top.niunaijun.blackbox.fake.service.LoadedApkRegistry.forThisUser(activityInfo));
""",
        2,
    ),
    (
        # A request the container's activity manager cannot match to any screen was dropped without
        # a trace (Google's sign-in screen "opened" and nothing appeared). Say so in the log.
        "core/system/am/ActivityStack.java",
        """        if (resolveInfo == null || resolveInfo.activityInfo == null) {
            return 0;
        }
""",
        """        if (resolveInfo == null || resolveInfo.activityInfo == null) {
            Log.w(TAG, "startActivityLocked: no screen in space " + userId + " answers "
                    + top.niunaijun.blackbox.fake.service.NewIntentCompat.describe(intent) + ", nothing is started");
            return 0;
        }
""",
        1,
    ),
    (
        # Google sign-in, the crash after the screen finally opened (build 42 report from the Lava):
        # Google's sign-in screen (AccountIntroActivity) died while it started, over and over, with
        # "SecurityException: You either need MANAGE_USERS, CREATE_USERS, or QUERY_USERS permission to:
        # query user", thrown by IUserManager.getUserInfo through the engine's user-service stub, which
        # passed the call on. Google Play services is a system app on a real phone and may ask Android's
        # user service such things; inside the container the call comes from this app, which may not.
        # (A second one, "check getProfileType", was asked for user 0 from a process of user 10.)
        # Keep asking the system first; when it refuses a question (get..., is..., has..., can...) with
        # a SecurityException, answer from UserServiceAnswers (an ordinary, unrestricted owner user) and
        # remember the refusal. A refused change (set..., create..., remove...) stays refused.
        "fake/service/IUserManagerProxy.java",
        """    public boolean isBadEnv() {
        return false;
    }
""",
        """    public boolean isBadEnv() {
        return false;
    }

    @Override
    public Object invoke(Object proxy, Method method, Object[] args) throws Throwable {
        if (!BlackBoxCore.get().isBlackProcess()) {
            return super.invoke(proxy, method, args);
        }
        String key = UserServiceAnswers.keyOf(method, args);
        if (UserServiceAnswers.isRefused(key)) {
            return UserServiceAnswers.answer(method, args);
        }
        try {
            return super.invoke(proxy, method, args);
        } catch (Throwable e) {
            SecurityException refusal = UserServiceAnswers.refusalIn(e);
            if (refusal == null || !UserServiceAnswers.isQuery(method)) {
                throw e;
            }
            UserServiceAnswers.noteRefused(key, method, refusal);
            return UserServiceAnswers.answer(method, args);
        }
    }
""",
        1,
    ),
    (
        # Google Play Store and Google Play services closed a few seconds after they started, on
        # Android 14 and 15, and Google's sign-in screen ended in "problem communicating with Google
        # servers". Chrome's network code in them asks Android about each network with
        # ConnectivityManager.getNetworkInfo(Network), which hands over the caller's own uid. A virtual
        # app is told its uid is a made-up one, Android 14 and 15 refuse a question about any uid but the
        # caller's own (to callers without the download manager's or the network stack's permissions),
        # and Chrome aborts the process when its start-up throws. NetworkInfoForUid asks with the real
        # uid, which is what an ordinary app does; if Android still refuses, the app is told there is a
        # connected network instead of being crashed. Older Android never refused this, and for them the
        # call is unchanged.
        "fake/service/IConnectivityManagerProxy.java",
        """    @ProxyMethod("getActiveNetworkInfoForUid")""",
        """    @ProxyMethod("getNetworkInfoForUid")
    public static class GetNetworkInfoForUid extends MethodHook {
        @Override
        protected Object hook(Object who, Method method, Object[] args) throws Throwable {
            try {
                return NetworkInfoForUid.ask(who, method, args);
            } catch (SecurityException refused) {
                Slog.w(TAG, "getNetworkInfoForUid refused by the system (" + refused.getMessage()
                        + "), answering with a connected network");
                return createNetworkInfo(ConnectivityManager.TYPE_WIFI, 0, "WIFI", "");
            }
        }
    }

    @ProxyMethod("getActiveNetworkInfoForUid")""",
        1,
    ),
    (
        # Google Play services crashed at start on a phone whose container app runs in a second Android
        # user: it broadcast to user 0, Android refused with a SecurityException, the hook that sent the
        # broadcast made the call itself so the refusal came wrapped in an InvocationTargetException,
        # the engine's own handler (it only knew the bare exception) ran the whole call a second time and
        # then let the app crash. A refusal, bare or wrapped, is now answered once, with the "nothing
        # happened" value of the type the method returns (the engine also answered "false" for methods
        # that return a number and "null" for ones that return a primitive, which crash on their own).
        # The first part renames the engine's handler and wraps it; the second keeps it from running the
        # call again after a refusal.
        "fake/service/IActivityManagerProxy.java",
        """    @Override
    public Object invoke(Object proxy, Method method, Object[] args) throws Throwable {
        try {
            return super.invoke(proxy, method, args);
        } catch (SecurityException e) {""",
        """    @Override
    public Object invoke(Object proxy, Method method, Object[] args) throws Throwable {
        try {
            return ActivityServiceAnswers.fit(method, invokeOnce(proxy, method, args));
        } catch (Throwable e) {
            if (ActivityServiceAnswers.isRefusal(e)) {
                Slog.w(TAG, "ActivityManager invoke: the system refused " + method.getName()
                        + ", answering with the default of its type");
                return ActivityServiceAnswers.defaultFor(method);
            }
            throw e;
        }
    }

    private Object invokeOnce(Object proxy, Method method, Object[] args) throws Throwable {
        try {
            return super.invoke(proxy, method, args);
        } catch (SecurityException e) {""",
        1,
    ),
    (
        "fake/service/IActivityManagerProxy.java",
        """            Slog.e(TAG, "ActivityManager invoke: Unexpected error in " + method.getName(), e);
            return super.invoke(proxy, method, args);""",
        """            Slog.e(TAG, "ActivityManager invoke: Unexpected error in " + method.getName(), e);
            if (ActivityServiceAnswers.isRefusal(e)) {
                throw e;
            }
            return super.invoke(proxy, method, args);""",
        1,
    ),
    (
        # Who is calling, for a call from one virtual app to another (see CallingGuest): the engine told
        # the receiving process that every caller is the app that happened to start that process, so
        # Google Play services (started by Play Store) saw its own other processes as Play Store and
        # refused them ("Package com.google.android.gms does not belong to uid=10003"). The receiver now
        # asks the container's service which virtual app runs the calling process. Second, a call that
        # carries an AttributionSource (every content provider call, Android 12 and newer) is checked
        # against the caller's uid while it is read, and the uid in it is not the one the container
        # reports, so the providers of one virtual app refused the calls of another (Play services
        # answering Play Store); while that check runs, the caller is reported as the system, which
        # passes it. (Calls to providers of the real system are corrected on the sending side, below.)
        "core/NativeCore.java",
        """            if (origCallingUid == BlackBoxCore.getHostUid()) {""",
        """            if (origCallingUid == BlackBoxCore.getHostUid()) {
                if (top.niunaijun.blackbox.fake.service.CallingGuest.insideAttributionCheck()) {
                    return Process.SYSTEM_UID;
                }""",
        1,
    ),
    (
        "core/NativeCore.java",
        """                    int callingBUid = BlackBoxCore.getCallingBUid();""",
        """                    int exactBUid = top.niunaijun.blackbox.fake.service.CallingGuest.uidOfCaller();
                    int callingBUid = exactBUid > 0 ? exactBUid : BlackBoxCore.getCallingBUid();""",
        1,
    ),
    (
        # The container's service answers the lookup above: which virtual app runs this real process.
        "core/system/am/BActivityManagerService.java",
        """    private UserSpace getOrCreateSpaceLocked(int userId) {""",
        """    @Override
    public int getBUidByPid(int pid) throws RemoteException {
        try {
            ProcessRecord record = BProcessManagerService.get().findProcessByPid(pid);
            return record == null ? -1 : record.buid;
        } catch (Throwable e) {
            // the list of processes changed while it was read: this lookup is only a help, so no error
            return -1;
        }
    }

    private UserSpace getOrCreateSpaceLocked(int userId) {""",
        1,
    ),
    (
        # Android 12 and newer: a call to a provider of the real system (Google's providers) carries an
        # AttributionSource whose uid must be the real caller's. The engine's wrapper tried to correct it
        # with field names that do not exist there, so it corrected nothing, Google's provider refused
        # every call ("Calling uid: 10493 doesn't match source uid: 10003") and the wrapper answered with
        # an empty result: Google Play Store never read its device id ("Unexpected android-id = 0").
        # RealProviderSource corrects the source with the helper the settings wrapper already uses.
        "fake/service/context/providers/ContentProviderStub.java",
        """        String methodName = method.getName();""",
        """        top.niunaijun.blackbox.fake.service.RealProviderSource.fix(mAppPkg, args);
        String methodName = method.getName();""",
        1,
    ),
    (
        # "All accounts" is a question without a type (AccountManager.getAccounts()), and Android answers it
        # with every account. The container's account service compared every account's type with "null",
        # found none, and answered with nothing, so an app that asks that way (Google Play Store does)
        # saw no account at all although the sign-in had succeeded, and asked for a sign-in again.
        "core/system/accounts/BAccountManagerService.java",
        """    public Account[] getAccountsAsUser(String accountType, int userId) throws RemoteException {""",
        """    public Account[] getAccountsAsUser(String accountType, int userId) throws RemoteException {
        if (accountType == null) {
            BUserAccounts everything = getUserAccounts(userId);
            List<Account> all = new ArrayList<>();
            synchronized (everything.lock) {
                for (BAccount account : everything.accounts) {
                    all.add(account.account);
                }
            }
            return all.toArray(new Account[]{});
        }""",
        1,
    ),
    (
        "core/system/accounts/BAccountManagerService.java",
        """    public Account[] getAccountsByTypeForPackage(String type, String packageName, int userId) throws RemoteException {""",
        """    public Account[] getAccountsByTypeForPackage(String type, String packageName, int userId) throws RemoteException {
        if (type == null) {
            // no type: every account the package may see
            return getAccountsForPackage(packageName, 0, userId);
        }""",
        1,
    ),
    (
        # Who asks, as Google Play services is told it: a login token or a new account is requested from
        # Google Play services with the uid of the asking app in the request, and Google checks that uid
        # against the package the app names ("Only 0p apps are allowed to call this API" for Play Store's
        # addAccount, which arrived with the container's uid). Every virtual app has the container's uid
        # for Android, so the request now carries the uid the asking app has inside the container
        # (AuthenticatorCaller); a caller that is no virtual app keeps its own. The options are passed in so that
        # the "Check Play Store login" button of this app can ask as Play Store (a call from no virtual app only).
        "core/system/accounts/BAccountManagerService.java",
        """        loginOptions.putInt(AccountManager.KEY_CALLER_UID, Binder.getCallingUid());""",
        """        final int uidForGoogle = AuthenticatorCaller.uidOfCaller(loginOptions);
        loginOptions.putInt(AccountManager.KEY_CALLER_UID, uidForGoogle);
        TokenRequestNotes.request(callerPkg, authTokenType, uidForGoogle, customTokens, accounts, account);""",
        1,
    ),
    (
        # Android 15 checks the package a caller names against the caller's uid in many calls of the
        # device policy service ("Caller with uid 10493 is not com.google.android.gms"). In the
        # container the uid is this app's and the package is the virtual app's, so Google Play services'
        # account chooser (and the question whether account management is turned off, which comes
        # before every sign-in) died with a SecurityException on Android 15; Android 14 does not ask for
        # the package. The package is now this app's own, and a refused question that only asks is
        # answered with "nothing" (DevicePolicyCaller).
        "fake/service/IDevicePolicyManagerProxy.java",
        """    @ProxyMethod("getStorageEncryptionStatus")""",
        """    @Override
    public Object invoke(Object proxy, Method method, Object[] args) throws Throwable {
        DevicePolicyCaller.useHostPackage(args);
        try {
            return super.invoke(proxy, method, args);
        } catch (Throwable e) {
            if (DevicePolicyCaller.canAnswerHarmlessly(method, e)) {
                return DevicePolicyCaller.harmlessAnswer(method, e);
            }
            throw e;
        }
    }

    @ProxyMethod("getStorageEncryptionStatus")""",
        1,
    ),
    (
        # A launch no screen of the container can take goes to the phone itself. It is written into the log
        # (where it goes, never any value) so a report can tell a sign-in that left for Chrome from one that failed.
        "fake/service/ActivityManagerCommonProxy.java",
        """                    intent.setPackage(origPackage);""",
        """                    intent.setPackage(origPackage);
                    top.niunaijun.blackbox.fake.service.ExternalLinks.noteLeaving(
                            "no screen in the container takes it", intent);""",
        1,
    ),
    (
        # What Google Play services answered to a request for a token goes into the log (the length of a
        # token, the screen it asks to show, or its error), next to the line written when the request came.
        "core/system/accounts/BAccountManagerService.java",
        """                    if (intent != null && notifyOnAuthFailure && !customTokens) {""",
        """                    TokenRequestNotes.answered(callerPkg,
                            result.getString(AccountManager.KEY_AUTHTOKEN) == null ? -1
                                    : result.getString(AccountManager.KEY_AUTHTOKEN).length(),
                            intent == null || intent.getComponent() == null ? null
                                    : intent.getComponent().flattenToShortString(),
                            intent == null ? null : intent.getAction(),
                            result.getInt(AccountManager.KEY_ERROR_CODE, -1),
                            result.getString(AccountManager.KEY_ERROR_MESSAGE), result.keySet());
                    if (intent != null && notifyOnAuthFailure && !customTokens) {""",
        1,
    ),
    (
        # "This token does not work any more" (invalidateAuthToken, the usual way for an app to recover from
        # an expired token) removed the token from the account's DATA instead of from its saved tokens, so
        # the saved token stayed and every new request got the same dead token back. Android removes every
        # saved token of the accounts of that type that equals it. Only an authenticator whose tokens the
        # container keeps itself is affected; the log line "token request: ..." says whether Google's is one.
        "core/system/accounts/BAccountManagerService.java",
        """                    account.accountUserData.values().remove(authToken);""",
        """                    account.authTokens.values().removeAll(java.util.Collections.singleton(authToken));""",
        1,
    ),
    (
        # AccountManager.getAccounts() ("every account") is its own call of Android's account service,
        # getAccounts(type, package), and not a getAccountsAsUser: the engine hooked the others but not this
        # one, so it went to the phone's real account service and an app in the container was told about
        # the accounts of the PHONE (none, or the person's own, depending on the phone) instead of the ones
        # in the container. It is now answered by the container's account service like the others.
        "fake/service/IAccountManagerProxy.java",
        """    @ProxyMethod("getAccountsAsUser")""",
        """    @ProxyMethod("getAccounts")
    public static class getAccounts extends MethodHook {

        @Override
        protected Object hook(Object who, Method method, Object[] args) throws Throwable {
            String type = args != null && args.length > 0 && args[0] instanceof String ? (String) args[0] : null;
            Account[] accounts = BAccountManager.get().getAccountsAsUser(type);
            return accounts == null ? new Account[0] : accounts;
        }
    }

    @ProxyMethod("getAccountsAsUser")""",
        1,
    ),
]


BGMUTE_MODULE = """

# --- BG App Runner: native audio mute for virtual apps (added by scripts/apply_overlay.py)
include $(CLEAR_VARS)
LOCAL_MODULE := bgmute
LOCAL_SRC_FILES := BgMute/BgMute.cpp
LOCAL_C_INCLUDES += $(LOCAL_PATH)
LOCAL_CPPFLAGS += -std=c++17 -fno-rtti -w
LOCAL_LDFLAGS += -Wl,--gc-sections,-z,max-page-size=16384
LOCAL_STATIC_LIBRARIES := libdobby xdl
LOCAL_LDLIBS := -llog
include $(BUILD_SHARED_LIBRARY)
"""

# ---------------------------------------------------------------------------------------------
# App patches (the manager app, not the engine core)
#
# Fix: the list of the "+" button ("Installed App") left out every app that came with the phone, so YouTube,
# Chrome, Gmail, Maps, Photos... could not be found. The decision now lives in PhoneAppRules (an overlay
# file); the list code only asks it. Apps the person installed are offered as before, then the preinstalled
# ones that have a launcher icon, each group sorted by name.
# ---------------------------------------------------------------------------------------------

APP_ROOT = Path("app/src/main/java/top/niunaijun/blackboxa")
APP_PATCH_MARKER = "PhoneAppRules"

# (file under APP_ROOT, old text, new text, expected number of occurrences of old text)
APP_PATCHES = [
    (
        "data/AppsRepository.kt",
        """                val installedList = mutableListOf<AppInfo>()

                for (installedApplication in installedApplications) {
                    try {
                        val file = File(installedApplication.sourceDir)

                        if ((installedApplication.flags and ApplicationInfo.FLAG_SYSTEM) != 0)
                                continue
""",
        """                val installedList = mutableListOf<AppInfo>()
                // BG App Runner: apps that came with the phone and have a launcher icon are offered too.
                val launcherPackages = PhoneAppRules.launcherPackages(BlackBoxCore.getPackageManager())
                val preinstalled = HashSet<String>()

                for (installedApplication in installedApplications) {
                    try {
                        val file = File(installedApplication.sourceDir)

                        if (!PhoneAppRules.wanted(
                                        installedApplication.flags,
                                        installedApplication.packageName,
                                        launcherPackages))
                                continue
                        if (PhoneAppRules.isPreinstalled(installedApplication.flags))
                                preinstalled.add(installedApplication.packageName)
""",
        1,
    ),
    (
        "data/AppsRepository.kt",
        """                this.mInstalledList.clear()
                this.mInstalledList.addAll(installedList)
""",
        """                this.mInstalledList.clear()
                // Apps the person installed first, then the ones that came with the phone; each by name.
                this.mInstalledList.addAll(
                        installedList.sortedWith(
                                compareBy<AppInfo>(
                                        { preinstalled.contains(it.packageName) },
                                        { it.name.lowercase() })))
""",
        1,
    ),
]



def patch_native_module(engine: Path) -> None:
    mk = engine / "Bcore/src/main/cpp/Android.mk"
    if not mk.is_file():
        fail(f"{mk} not found; the engine layout changed")
    text = mk.read_text(encoding="utf-8")
    if "LOCAL_MODULE := bgmute" in text:
        print("native bgmute module already registered, skipping")
        return
    if not (engine / "Bcore/src/main/cpp/BgMute/BgMute.cpp").is_file():
        fail("overlay/Bcore/src/main/cpp/BgMute/BgMute.cpp was not copied into the engine")
    mk.write_text(text.rstrip("\n") + "\n" + BGMUTE_MODULE, encoding="utf-8")
    print("registered the bgmute native module")


# Every build is signed with the same key. A debug build otherwise gets a new random key on every
# fresh machine, so each update had to be installed after an uninstall, which erased everything inside
# the container. The first attempt (putting the key at ~/.android/debug.keystore) was ignored by
# Gradle, so the key file is now named explicitly in the app module's signing config.
SIGNING_KEYSTORE_NAME = "fixed-debug.keystore"
SIGNING_ANCHOR = """    buildTypes {
        release {
            signingConfig signingConfigs.debug
"""
SIGNING_BLOCK = f"""    // BG App Runner: sign every build with the same key (see signing/ in the overlay repository).
    signingConfigs {{
        debug {{
            storeFile file("{SIGNING_KEYSTORE_NAME}")
            storePassword "android"
            keyAlias "androiddebugkey"
            keyPassword "android"
        }}
    }}

"""


def patch_signing(engine: Path, repo: Path) -> None:
    gradle = engine / "app/build.gradle"
    if not gradle.is_file():
        fail(f"{gradle} not found; the engine layout changed")
    keystore = repo / "signing" / "debug.keystore"
    if not keystore.is_file():
        fail(f"{keystore} not found")
    # Always (re)place the key file; the workflow may later replace it with the owner's own key.
    shutil.copyfile(keystore, engine / "app" / SIGNING_KEYSTORE_NAME)
    text = gradle.read_text(encoding="utf-8")
    if SIGNING_KEYSTORE_NAME in text:
        print("fixed signing key already set up, skipping")
        return
    found = text.count(SIGNING_ANCHOR)
    if found != 1:
        fail(f"app/build.gradle: expected 1 match of the signing anchor, found {found}; "
             "the engine changed, so pin an older engine_ref or update scripts/apply_overlay.py")
    gradle.write_text(text.replace(SIGNING_ANCHOR, SIGNING_BLOCK + SIGNING_ANCHOR, 1), encoding="utf-8")
    print("signing every build with signing/debug.keystore")


def patch_keep_alive(engine: Path) -> None:
    root = engine / ENGINE_ROOT
    marker = root / "fake/service/HCallbackProxy.java"
    if not marker.is_file():
        fail(f"{marker} not found; the engine layout changed")
    if KEEP_PATCH_MARKER in marker.read_text(encoding="utf-8"):
        print("keep-alive engine patch already applied, skipping")
        return
    texts = {}
    for rel, old, new, count in KEEP_PATCHES:
        file = root / rel
        if not file.is_file():
            fail(f"{file} not found; the engine layout changed")
        text = texts.setdefault(rel, file.read_text(encoding="utf-8"))
        found = text.count(old)
        if found != count:
            fail(f"{rel}: expected {count} match(es) of the keep-alive patch anchor, found {found}; "
                 "the engine changed, so pin an older engine_ref or update scripts/apply_overlay.py")
    for rel, old, new, count in KEEP_PATCHES:
        texts[rel] = texts[rel].replace(old, new)
    for rel, text in texts.items():
        (root / rel).write_text(text, encoding="utf-8")
    print(f"patched {len(texts)} engine files for keep-alive support")


def patch_engine(engine: Path) -> None:
    root = engine / ENGINE_ROOT
    marker_file = root / "app/BActivityThread.java"
    if not marker_file.is_file():
        fail(f"{marker_file} not found; the engine layout changed")
    if "getVisibleUid" in marker_file.read_text(encoding="utf-8"):
        print("engine already patched, skipping")
        return

    # Check every anchor first so a changed engine fails before anything is half-patched.
    texts = {}
    for rel, old, new, count in ENGINE_PATCHES:
        file = root / rel
        if not file.is_file():
            fail(f"{file} not found; the engine layout changed")
        text = texts.setdefault(rel, file.read_text(encoding="utf-8"))
        found = text.count(old)
        if found != count:
            fail(f"{rel}: expected {count} match(es) of the patch anchor, found {found}; "
                 "the engine changed, so pin an older engine_ref or update scripts/apply_overlay.py")
    for rel, old, new, count in ENGINE_PATCHES:
        texts[rel] = texts[rel].replace(old, new)
    for rel, text in texts.items():
        (root / rel).write_text(text, encoding="utf-8")
    print(f"patched {len(texts)} engine files for secondary-user support")


def patch_app(engine: Path) -> None:
    root = engine / APP_ROOT
    marker_file = root / "data/AppsRepository.kt"
    if not marker_file.is_file():
        fail(f"{marker_file} not found; the engine layout changed")
    if APP_PATCH_MARKER in marker_file.read_text(encoding="utf-8"):
        print("app list patch already applied, skipping")
        return
    texts = {}
    for rel, old, new, count in APP_PATCHES:
        file = root / rel
        if not file.is_file():
            fail(f"{file} not found; the engine layout changed")
        text = texts.setdefault(rel, file.read_text(encoding="utf-8"))
        found = text.count(old)
        if found != count:
            fail(f"{rel}: expected {count} match(es) of the app patch anchor, found {found}; "
                 "the engine changed, so pin an older engine_ref or update scripts/apply_overlay.py")
    for rel, old, new, count in APP_PATCHES:
        texts[rel] = texts[rel].replace(old, new)
    for rel, text in texts.items():
        (root / rel).write_text(text, encoding="utf-8")
    print(f"patched {len(texts)} app file(s) for the list of phone apps")


def main() -> None:
    if len(sys.argv) != 2:
        fail("usage: apply_overlay.py <engine-checkout>")

    engine = Path(sys.argv[1]).resolve()
    repo = Path(__file__).resolve().parent.parent
    overlay_app = repo / "overlay" / "app"
    app = engine / "app"
    manifest = app / "src" / "main" / "AndroidManifest.xml"

    if not manifest.is_file():
        fail(f"{manifest} not found; is {engine} a NewBlackbox checkout?")

    shutil.copytree(overlay_app, app, dirs_exist_ok=True)
    overlay_core = repo / "overlay" / "Bcore"
    if overlay_core.is_dir():
        shutil.copytree(overlay_core, engine / "Bcore", dirs_exist_ok=True)
    patch_engine(engine)
    patch_app(engine)
    patch_keep_alive(engine)
    patch_native_module(engine)
    patch_signing(engine, repo)

    text = manifest.read_text(encoding="utf-8")
    if "runner.RunnerActivity" in text:
        print("manifest already patched, nothing to do")
        return

    if "<application" not in text or "</application>" not in text:
        fail("manifest has no <application> element")
    if text.count(LAUNCHER_CATEGORY) != 1:
        fail(f"expected exactly one LAUNCHER category, found {text.count(LAUNCHER_CATEGORY)}")

    missing = [p for p in PERMISSIONS if f'android:name="{p}"' not in text]
    block = "".join(f'<uses-permission android:name="{p}" />\n    ' for p in missing)
    text = text.replace("<application", block + "<application", 1)

    # The engine's own welcome screen stops being a launcher; RunnerActivity opens it.
    text = text.replace(LAUNCHER_CATEGORY, "", 1)

    text = text.replace("</application>", COMPONENTS + "    </application>", 1)
    manifest.write_text(text, encoding="utf-8")
    print(f"patched {manifest}")


if __name__ == "__main__":
    main()
