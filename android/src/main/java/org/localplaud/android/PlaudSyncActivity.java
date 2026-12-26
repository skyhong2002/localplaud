package org.localplaud.android;

import android.Manifest;
import android.annotation.SuppressLint;
import android.app.Activity;
import android.app.AlertDialog;
import android.bluetooth.BluetoothAdapter;
import android.bluetooth.BluetoothDevice;
import android.bluetooth.BluetoothManager;
import android.bluetooth.le.BluetoothLeScanner;
import android.bluetooth.le.ScanRecord;
import android.bluetooth.le.ScanResult;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.hardware.usb.UsbConstants;
import android.hardware.usb.UsbDevice;
import android.hardware.usb.UsbManager;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.ParcelUuid;
import android.os.SystemClock;
import android.provider.Settings;
import android.view.Gravity;
import android.view.ViewGroup;
import android.view.WindowInsets;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import java.io.IOException;
import java.io.OutputStream;
import java.net.URI;
import java.util.List;
import java.util.Locale;
import java.util.Optional;
import java.util.function.Consumer;

public final class PlaudSyncActivity extends Activity {
    private static final String PLAUD_PACKAGE = "ai.plaud.android.plaud";
    private static final int BLUETOOTH_PERMISSION = 1;
    private static final String PLAUD_SERVICE_UUID = "00001910-0000-1000-8000-00805f9b34fb";
    private static final int NORDIC_COMPANY_ID = 0x0059;
    private static final String RESCAN_STATE = "plaud_rescan";
    private static final String RESCAN_TARGET = "target";
    private static final String RESCAN_DEADLINE = "deadline";
    private static final String RESCAN_BOOT_COUNT = "boot_count";
    private static final String RESCAN_SCANS_STARTED = "scans_started";
    private static final String RESCAN_REVISION = "revision";
    private static final String LEGACY_RESCAN_REVISION = "legacy";
    private static final BleLinkCoordinator<String> RECORDER_LINKS = new BleLinkCoordinator<>();

    private final Handler handler = new Handler(Looper.getMainLooper());
    private AndroidBleDiscovery discovery;
    private BleConnectionManager<String> recorderConnection;
    private BleConnectionManager.ManualRescan<String> retainedRescan;
    private Object retainedBleLab;
    private BleDeviceTestFixture bleFixture;
    private AndroidBluetoothState bluetoothState;
    private boolean screenStarted;
    private boolean adapterEnabled;
    private boolean sawAdvertising;
    private boolean sawNordic;
    private TextView usbStatus;
    private TextView bluetoothStatus;
    private Button scanButton;
    private Button rescanButton;
    private Button bluetoothSettingsButton;
    private Button usbButton;
    private boolean adapterSupported;
    private TextView connectionStatus;
    private TextView uploadStatus;
    private TextView uploadNetworkStatus;
    private UploadNetworkMonitor uploadNetworkMonitor;
    private Button startApprovalButton;
    private Button uploadPendingButton;
    private static final int EXPORT_AUDIO = 21;
    private LinearLayout recovery;
    private RecordingUploadQueue.Retained exporting;
    private RecordingUploadApproval approval;
    private RecordingUploadApproval.Grant uploadGrant;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        setTheme(R.style.SyncTheme);
        super.onCreate(savedInstanceState);
        Object retainedLab = null;
        if (getLastNonConfigurationInstance() instanceof RetainedBluetooth saved) {
            retainedRescan = saved.recorderRescan();
            retainedLab = saved.debugLab();
        }
        ScrollView scroll = new ScrollView(this);
        scroll.setBackgroundColor(getColor(R.color.sync_background));
        LinearLayout content = new LinearLayout(this) {
            @Override
            protected void onMeasure(int width, int height) {
                int column = Math.min(MeasureSpec.getSize(width), dp(640));
                super.onMeasure(MeasureSpec.makeMeasureSpec(column, MeasureSpec.EXACTLY), height);
            }
        };
        content.setOrientation(LinearLayout.VERTICAL);
        content.setPadding(dp(20), dp(24), dp(20), dp(32));
        scroll.addView(content, new ScrollView.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT,
                Gravity.CENTER_HORIZONTAL));
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            scroll.setOnApplyWindowInsetsListener((view, insets) -> {
                var bars = insets.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout());
                view.setPadding(bars.left, bars.top, bars.right, bars.bottom);
                return insets;
            });
        }
        setContentView(scroll);
        text(content, R.string.sync_plaud, 26);
        text(content, R.string.plaud_sync_diagnostics, 16);
        Button open = button(content, R.string.plaud_open_official_app, this::openPlaud);
        open.setBackgroundResource(R.drawable.sync_button_primary);
        open.setTextColor(getColor(R.color.sync_background));

        LinearLayout bluetooth = section(content, R.string.sync_bluetooth);
        bluetoothStatus = text(bluetooth, R.string.plaud_scan_idle, 16);
        bluetoothStatus.setAccessibilityLiveRegion(TextView.ACCESSIBILITY_LIVE_REGION_POLITE);
        scanButton = button(bluetooth, R.string.plaud_scan, this::requestScan);
        bluetoothSettingsButton = button(bluetooth, R.string.sync_open_bluetooth_settings, this::openBluetoothSettings);
        connectionStatus = text(bluetooth, R.string.plaud_connection_unavailable, 16);
        connectionStatus.setAccessibilityLiveRegion(TextView.ACCESSIBILITY_LIVE_REGION_POLITE);
        rescanButton = button(bluetooth, R.string.plaud_rescan, this::requestRescan);
        refreshScanButtons();
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.S) {
            bluetoothStatus.setText(R.string.plaud_scan_android_version);
            scanButton.setEnabled(false);
        }
        LinearLayout usb = section(content, R.string.sync_usb);
        usbStatus = text(usb, R.string.plaud_usb_unavailable, 16);
        usbStatus.setAccessibilityLiveRegion(TextView.ACCESSIBILITY_LIVE_REGION_POLITE);
        usbButton = button(usb, R.string.plaud_check_usb, this::refreshUsb);
        bleFixture = BleDeviceTestFixture.install(this, content, handler, retainedLab);
        if (BuildConfig.DEBUG) {
            LinearLayout upload = section(content, R.string.sync_upload_test);
            uploadNetworkStatus = text(upload, R.string.plaud_upload_network_blocked, 16);
            uploadNetworkStatus.setAccessibilityLiveRegion(TextView.ACCESSIBILITY_LIVE_REGION_POLITE);
            uploadNetworkStatus.setVisibility(TextView.GONE);
            uploadStatus = text(upload, R.string.plaud_approval_idle, 16);
            uploadStatus.setAccessibilityLiveRegion(TextView.ACCESSIBILITY_LIVE_REGION_POLITE);
            startApprovalButton = button(upload, R.string.plaud_approval_start, this::startUploadApproval);
            uploadPendingButton = button(upload, R.string.plaud_approval_check, this::checkApproval);
            uploadPendingButton.setEnabled(false);
            recovery = new LinearLayout(this);
            recovery.setOrientation(LinearLayout.VERTICAL);
            upload.addView(recovery);
        }
    }

    @Override
    protected void onStart() {
        super.onStart();
        screenStarted = true;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            bluetoothState = new AndroidBluetoothState(this, this::adapterChanged);
            bluetoothState.start();
            restoreScanBudget();
        }
        if (BuildConfig.DEBUG) {
            uploadNetworkMonitor = UploadNetworkMonitor.start(this, uploadNetworkStatus, handler);
        }
    }

    private void startUploadApproval() {
        RecordingUploadApproval pending = new RecordingUploadApproval(URI.create(BuildConfig.WORKSPACE_ORIGIN), BuildConfig.DEBUG);
        new AlertDialog.Builder(this)
                .setTitle(R.string.plaud_approval_start)
                .setMessage(getString(R.string.plaud_approval_code, pending.comparisonCode()))
                .setNegativeButton(android.R.string.cancel, null)
                .setPositiveButton(R.string.plaud_approval_open_browser, (dialog, which) -> openUploadApproval(pending))
                .show();
    }

    private void openUploadApproval(RecordingUploadApproval pending) {
        try {
            startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(pending.browserUri().toString())));
            approval = pending;
            clearGrant();
            uploadPendingButton.setEnabled(true);
            uploadStatus.setText(getString(R.string.plaud_approval_code, pending.comparisonCode()));
        } catch (ActivityNotFoundException error) {
            uploadStatus.setText(R.string.plaud_approval_browser_missing);
        }
    }

    private void clearGrant() {
        uploadGrant = null;
        exporting = null;
        recovery.removeAllViews();
        uploadPendingButton.setText(R.string.plaud_approval_check);
    }

    private void busy(boolean working) {
        startApprovalButton.setEnabled(!working);
        uploadPendingButton.setEnabled(!working && approval != null);
        if (working) {
            recovery.removeAllViews();
            uploadStatus.setText(R.string.plaud_approval_checking);
        }
    }

    private void expireGrant() {
        approval = null;
        clearGrant();
        busy(false);
        uploadStatus.setText(R.string.plaud_approval_expired);
    }

    private String destination(RecordingUploadApproval.Grant grant) {
        return getString(R.string.upload_destination, BuildConfig.WORKSPACE_ORIGIN,
                grant.accountId, grant.workspaceId, grant.sessionId);
    }

    private void checkApproval() {
        RecordingUploadApproval pending = approval;
        if (uploadGrant != null) {
            reviewQueue(uploadGrant, null);
            return;
        }
        if (pending == null) {
            return;
        }
        busy(true);
        new Thread(() -> {
            try {
                RecordingUploadApproval.Grant grant = pending.claim();
                handler.post(() -> {
                    if (isDestroyed() || isFinishing()) {
                        return;
                    }
                    busy(false);
                    if (grant == null) {
                        uploadStatus.setText(R.string.plaud_approval_waiting);
                    } else if (grant.isExpired() || !screenStarted) {
                        expireGrant();
                    } else {
                        confirmGrant(grant);
                    }
                });
            } catch (IOException | IllegalArgumentException error) {
                handler.post(() -> {
                    if (!isDestroyed()) {
                        expireGrant();
                        uploadStatus.setText(R.string.plaud_approval_failed);
                    }
                });
            }
        }, "localplaud-claim").start();
    }

    private void confirmGrant(RecordingUploadApproval.Grant grant) {
        uploadPendingButton.setEnabled(false);
        uploadStatus.setText(R.string.upload_verify);
        new AlertDialog.Builder(this)
                .setTitle(R.string.upload_verify)
                .setMessage(destination(grant))
                .setNegativeButton(android.R.string.cancel, null)
                .setPositiveButton(R.string.upload_review, (dialog, which) -> {
                    uploadGrant = grant;
                    uploadPendingButton.setText(R.string.upload_refresh);
                    reviewQueue(grant, null);
                }).show();
    }

    private interface QueueAction {
        String run(RecordingUploadQueue queue) throws IOException;
    }

    private void reviewQueue(RecordingUploadApproval.Grant grant, QueueAction action) {
        if (grant != uploadGrant || !startApprovalButton.isEnabled()) {
            return;
        }
        if (grant.isExpired()) {
            expireGrant();
            return;
        }
        busy(true);
        new Thread(() -> {
            try {
                RecordingUploadQueue queue = RecordingUploadQueue.forOrigin(
                        getNoBackupFilesDir().toPath().resolve("recording-uploads"),
                        BuildConfig.WORKSPACE_ORIGIN, grant.scope);
                String result = action == null ? null : action.run(queue);
                int pending = queue.pending().size();
                RecordingUploadQueue.Diagnostics diagnostics = queue.lastScan();
                handler.post(() -> {
                    if (!isDestroyed() && uploadGrant == grant) {
                        busy(false);
                        if (grant.isExpired()) {
                            expireGrant();
                            return;
                        }
                        showQueue(grant, result, pending, diagnostics);
                    }
                });
            } catch (IOException | IllegalArgumentException | SecurityException error) {
                handler.post(() -> {
                    if (!isDestroyed() && uploadGrant == grant) {
                        busy(false);
                        if (error instanceof RecordingUploader.Rejected rejected && rejected.status == 401) {
                            expireGrant();
                        } else {
                            uploadStatus.setText(R.string.plaud_approval_failed);
                        }
                    }
                });
            }
        }, "localplaud-upload-test").start();
    }

    private void showQueue(RecordingUploadApproval.Grant grant, String result, int pending,
            RecordingUploadQueue.Diagnostics diagnostics) {
        uploadStatus.setText(destination(grant) + "\n" + (result == null ? "" : result + "\n")
                + getString(R.string.upload_counts, pending, diagnostics.retained.size(), diagnostics.unavailable));
        if (pending > 0) {
            button(recovery, R.string.upload_send, () -> reviewQueue(grant, queue -> {
                RecordingUploader.BatchResult batch = new RecordingUploader().uploadPending(queue, grant.scope, grant.token);
                if (batch.unauthorized) {
                    throw new RecordingUploader.Rejected(401);
                }
                return getString(R.string.plaud_approval_uploaded, batch.uploaded);
            }));
        }
        for (RecordingUploadQueue.Retained item : diagnostics.retained) {
            int reason = item.failed == null ? R.string.upload_quarantine : switch (item.failed.failureStatus) {
                case 409 -> R.string.upload_conflict;
                case 413 -> R.string.upload_large;
                case 415 -> R.string.upload_type;
                default -> R.string.upload_invalid;
            };
            text(recovery, reason, 16).setText(item.label() + "\n" + getString(reason) + "\n"
                    + getString(item.hasAudio ? R.string.upload_available : R.string.upload_missing));
            if (item.canRetry()) {
                button(recovery, R.string.upload_requeue, () -> reviewQueue(grant, queue -> {
                    queue.requeue(item);
                    return getString(R.string.upload_queued);
                }));
            }
            if (item.hasAudio) {
                button(recovery, R.string.upload_export, () -> {
                    if (grant != uploadGrant || grant.isExpired()) {
                        expireGrant();
                        return;
                    }
                    try {
                        exporting = item;
                        startActivityForResult(new Intent(Intent.ACTION_CREATE_DOCUMENT)
                                .addCategory(Intent.CATEGORY_OPENABLE).setType("application/octet-stream")
                                .putExtra(Intent.EXTRA_TITLE, item.failed == null
                                        ? "recovered-" + item.label() + ".bin" : item.failed.filename), EXPORT_AUDIO);
                    } catch (ActivityNotFoundException error) {
                        exporting = null;
                        uploadStatus.setText(R.string.plaud_approval_failed);
                    }
                });
            }
        }
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode != EXPORT_AUDIO || resultCode != RESULT_OK) {
            if (requestCode == EXPORT_AUDIO) {
                exporting = null;
            }
            return;
        }
        if (exporting == null) {
            // Recreation cleared the confirmed grant. Never infer a new owner.
            uploadStatus.setText(R.string.upload_interrupted);
            return;
        }
        RecordingUploadQueue.Retained item = exporting;
        exporting = null;
        Uri target = data == null ? null : data.getData();
        if (target != null && "content".equals(target.getScheme())) {
            reviewQueue(uploadGrant, queue -> {
                try (OutputStream output = getContentResolver().openOutputStream(target, "wt")) {
                    if (output == null) {
                        throw new IOException("Export destination unavailable");
                    }
                    queue.exportAudio(item, output);
                }
                return getString(R.string.upload_exported);
            });
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (bluetoothState != null) {
            bluetoothState.refresh();
        }
        refreshUsb();
    }

    @Override
    protected void onStop() {
        screenStarted = false;
        boolean recreating = isChangingConfigurations();
        retainedRescan = recreating && recorderConnection != null
                ? recorderConnection.manualRescanForRecreation() : null;
        if (bluetoothState != null) {
            bluetoothState.stop();
            bluetoothState = null;
        }
        if (uploadNetworkMonitor != null) {
            uploadNetworkMonitor.stop();
            uploadNetworkMonitor = null;
        }
        if (discovery != null) {
            endScan(R.string.plaud_scan_idle);
        }
        clearRecorderConnection();
        retainedBleLab = bleFixture.stop(recreating);
        super.onStop();
    }

    private SharedPreferences rescanJournal() {
        return getSharedPreferences(RESCAN_STATE, MODE_PRIVATE);
    }

    private BleScanJournal.Result replaceScanDebit(String expectedRevision, String nextRevision, String target,
            int scansStarted, long availableAfter) {
        int bootCount = bootCount();
        if (bootCount < 0) {
            return BleScanJournal.Result.STORAGE_FAILURE;
        }
        var preferences = rescanJournal();
        return BleScanJournal.replace(expectedRevision,
                () -> savedScanBudget(preferences, bootCount).map(BleConnectionManager.SavedScanBudget::revision)
                        .orElse(null),
                () -> {
                    var editor = preferences.edit();
                    if (scansStarted == 0) {
                        return editor.clear().commit();
                    }
                    return editor.putString(RESCAN_TARGET, target).putInt(RESCAN_SCANS_STARTED, scansStarted)
                            .putLong(RESCAN_DEADLINE, availableAfter).putInt(RESCAN_BOOT_COUNT, bootCount)
                            .putString(RESCAN_REVISION, nextRevision).commit();
                });
    }

    private Optional<BleConnectionManager.SavedScanBudget<String>> savedScanBudget(
            SharedPreferences preferences, int bootCount) {
        var state = preferences.getAll();
        if (!(state.get(RESCAN_TARGET) instanceof String target) || !BluetoothAdapter.checkBluetoothAddress(target)
                || !(state.get(RESCAN_SCANS_STARTED) instanceof Integer scansStarted)
                || !(state.get(RESCAN_DEADLINE) instanceof Long deadline)
                || !(state.get(RESCAN_BOOT_COUNT) instanceof Integer savedBoot) || savedBoot != bootCount) {
            return Optional.empty();
        }
        String revision = state.get(RESCAN_REVISION) instanceof String value ? value : LEGACY_RESCAN_REVISION;
        return Optional.of(new BleConnectionManager.SavedScanBudget<>(target, scansStarted, deadline,
                savedBoot, revision));
    }

    private BleConnectionManager.ManualRescan<String> readSavedRescan() {
        int bootCount = bootCount();
        return savedScanBudget(rescanJournal(), bootCount)
                .map(saved -> saved.restoreForBoot(bootCount, SystemClock.elapsedRealtime())).orElse(null);
    }

    private int bootCount() {
        return Settings.Global.getInt(getContentResolver(), Settings.Global.BOOT_COUNT, -1);
    }

    @Override
    public Object onRetainNonConfigurationInstance() {
        return retainedRescan == null && retainedBleLab == null ? null
                : new RetainedBluetooth(retainedRescan, retainedBleLab);
    }

    private record RetainedBluetooth(BleConnectionManager.ManualRescan<String> recorderRescan, Object debugLab) {}

    private void restoreScanBudget() {
        var saved = retainedRescan != null ? retainedRescan : readSavedRescan();
        retainedRescan = null;
        if (saved != null) {
            prepareRecorderConnection(saved.target());
            recorderConnection.restoreManualRescan(saved);
        }
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }

    private LinearLayout section(LinearLayout parent, int title) {
        LinearLayout group = new LinearLayout(this);
        group.setOrientation(LinearLayout.VERTICAL);
        group.setPadding(dp(16), dp(8), dp(16), dp(16));
        group.setBackgroundResource(R.drawable.sync_card);
        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        params.topMargin = dp(20);
        parent.addView(group, params);
        text(group, title, 20);
        return group;
    }

    TextView text(LinearLayout parent, int resource, int size) {
        TextView view = new TextView(this);
        view.setText(resource);
        view.setTextSize(size);
        view.setLineSpacing(0, 1.15f);
        view.setTextColor(getColor(size >= 20 ? R.color.sync_ink : R.color.sync_body));
        view.setPadding(0, dp(8), 0, dp(8));
        if (size >= 20 && Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            view.setAccessibilityHeading(true);
        }
        parent.addView(view);
        return view;
    }

    Button button(LinearLayout parent, int resource, Runnable action) {
        Button view = new Button(this);
        view.setText(resource);
        view.setAllCaps(false);
        view.setMinHeight(dp(52));
        view.setTextSize(16);
        view.setSingleLine(false);
        view.setBackgroundResource(R.drawable.sync_button);
        view.setTextColor(getColorStateList(R.color.sync_button_text));
        view.setStateListAnimator(null);
        view.setOnClickListener(ignored -> action.run());
        parent.addView(view);
        return view;
    }

    private void refreshUsb() {
        UsbManager usb = getSystemService(UsbManager.class);
        if (usb == null || !getPackageManager().hasSystemFeature(PackageManager.FEATURE_USB_HOST)) {
            usbStatus.setText(R.string.plaud_usb_unavailable);
            usbButton.setVisibility(Button.GONE);
            return;
        }
        boolean peripheralFound = false;
        for (UsbDevice device : usb.getDeviceList().values()) {
            peripheralFound = true;
            if (device.getDeviceClass() == UsbConstants.USB_CLASS_MASS_STORAGE) {
                usbStatus.setText(R.string.plaud_usb_storage);
                return;
            }
            for (int index = 0; index < device.getInterfaceCount(); index++) {
                if (device.getInterface(index).getInterfaceClass() == UsbConstants.USB_CLASS_MASS_STORAGE) {
                    usbStatus.setText(R.string.plaud_usb_storage);
                    return;
                }
            }
        }
        usbStatus.setText(peripheralFound ? R.string.plaud_usb_other : R.string.plaud_usb_no_device);
    }

    private boolean hasBluetoothScanPermission() {
        return checkSelfPermission(Manifest.permission.BLUETOOTH_SCAN) == PackageManager.PERMISSION_GRANTED;
    }

    private void requestScan() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.S || !adapterEnabled || managedRescanPending()) {
            return;
        }
        if (!hasBluetoothScanPermission()) {
            requestPermissions(new String[] {Manifest.permission.BLUETOOTH_SCAN}, BLUETOOTH_PERMISSION);
            return;
        }
        startScan();
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode == BLUETOOTH_PERMISSION) {
            if (hasBluetoothScanPermission()) {
                startScan();
            } else {
                bluetoothStatus.setText(R.string.plaud_scan_permission);
            }
        }
    }

    private void startScan() {
        if (!screenStarted || !adapterEnabled || !hasBluetoothScanPermission() || discovery != null
                || managedRescanPending()) {
            return;
        }
        clearRecorderConnection();
        sawAdvertising = false;
        sawNordic = false;
        beginScan(R.string.plaud_scanning,
                result -> observeAdvertisement(result.getScanRecord(), result.getDevice()),
                this::finishScan, ignored -> {});
    }

    @SuppressLint("MissingPermission")
    private Runnable beginScan(int status, Consumer<ScanResult> seen, Runnable completed,
            Consumer<BleConnectionManager.ScanOutcome> failed) {
        try {
            BluetoothManager manager = getSystemService(BluetoothManager.class);
            BluetoothAdapter adapter = manager == null ? null : manager.getAdapter();
            BluetoothLeScanner scanner = adapter == null ? null : adapter.getBluetoothLeScanner();
            if (scanner == null) {
                endScan(R.string.plaud_scan_unavailable);
                failed.accept(BleConnectionManager.ScanOutcome.FAILED);
                return () -> {};
            }
            AndroidBleDiscovery scan = new AndroidBleDiscovery(scanner, handler);
            discovery = scan;
            refreshScanButtons();
            bluetoothStatus.setText(status);
            getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
            scan.start(result -> {
                if (discovery == scan) {
                    seen.accept(result);
                }
            }, () -> {
                if (discovery == scan) {
                    completed.run();
                }
            }, outcome -> {
                if (discovery != scan) {
                    return;
                }
                if (!hasBluetoothScanPermission()) {
                    endScan(R.string.plaud_scan_permission);
                    failed.accept(BleConnectionManager.ScanOutcome.FAILED);
                } else {
                    endScan(R.string.plaud_scan_failed);
                    failed.accept(outcome);
                }
            });
            return () -> {
                if (discovery == scan) {
                    endScan(R.string.plaud_scan_idle);
                }
            };
        } catch (SecurityException ignored) {
            endScan(R.string.plaud_scan_permission);
        } catch (IllegalStateException ignored) {
            endScan(R.string.plaud_scan_failed);
        }
        failed.accept(BleConnectionManager.ScanOutcome.FAILED);
        return () -> {};
    }

    private void observeAdvertisement(ScanRecord record, BluetoothDevice device) {
        sawAdvertising = true;
        if (record == null) {
            return;
        }
        List<ParcelUuid> services = record.getServiceUuids();
        if (services != null) {
            for (ParcelUuid service : services) {
                if (isPlaudAdvertisementService(service.toString())) {
                    recorderSeen(device, R.string.plaud_scan_service_match);
                    return;
                }
            }
        }
        if (isPlaudAdvertisementName(record.getDeviceName())) {
            recorderSeen(device, R.string.plaud_scan_match);
        } else if (record.getManufacturerSpecificData(NORDIC_COMPANY_ID) != null) {
            sawNordic = true;
        }
    }

    private void recorderSeen(BluetoothDevice device, int scanStatus) {
        endScan(scanStatus);
        String address = device.getAddress();
        prepareRecorderConnection(address);
        recorderConnection.start();
        recorderConnection.deviceSeen(address);
    }

    private void prepareRecorderConnection(String device) {
        recorderConnection = new BleConnectionManager<>(device, ignored -> null,
                BleDeviceStatus.scheduler(handler), this::renderConnection,
                (seen, finished) -> rescanRecorder(device, seen, finished), this::replaceScanDebit, this::readSavedRescan,
                RECORDER_LINKS);
        recorderConnection.adapterChanged(adapterEnabled);
    }

    private void renderConnection(BleConnectionManager.State state) {
        connectionStatus.setText(BleDeviceStatus.message(state));
        refreshScanButtons();
    }

    private boolean managedRescanPending() {
        if (recorderConnection == null) {
            return false;
        }
        return switch (recorderConnection.state()) {
            case WAITING_TO_RESCAN, RESCAN_COOLDOWN, RESCAN_READY, SCAN_STORAGE_FAILED, SCAN_BUDGET_CHANGED -> true;
            default -> false;
        };
    }

    private void refreshScanButtons() {
        var state = recorderConnection == null ? BleConnectionManager.State.STOPPED : recorderConnection.state();
        boolean otherCandidate = state == BleConnectionManager.State.SCAN_BUDGET_CHANGED;
        boolean manualRescan = state == BleConnectionManager.State.RESCAN_COOLDOWN
                || state == BleConnectionManager.State.RESCAN_READY || otherCandidate;
        boolean canScan = screenStarted && adapterEnabled && discovery == null;
        // With Bluetooth off, offer the way to turn it on instead of a dead scan button.
        boolean needsBluetooth = screenStarted && adapterSupported && !adapterEnabled;
        bluetoothSettingsButton.setVisibility(needsBluetooth ? Button.VISIBLE : Button.GONE);
        scanButton.setVisibility(manualRescan || needsBluetooth ? Button.GONE : Button.VISIBLE);
        scanButton.setEnabled(canScan && !managedRescanPending());
        rescanButton.setVisibility(manualRescan ? Button.VISIBLE : Button.GONE);
        rescanButton.setText(otherCandidate ? R.string.plaud_refresh_scan_budget : R.string.plaud_rescan);
        rescanButton.setEnabled(canScan && (state == BleConnectionManager.State.RESCAN_READY || otherCandidate));
    }

    private void requestRescan() {
        if (!screenStarted || !adapterEnabled || discovery != null || recorderConnection == null) {
            return;
        }
        if (recorderConnection.state() == BleConnectionManager.State.SCAN_BUDGET_CHANGED) {
            clearRecorderConnection();
            restoreScanBudget();
            return;
        }
        if (recorderConnection.state() != BleConnectionManager.State.RESCAN_READY) {
            return;
        }
        if (!hasBluetoothScanPermission()) {
            bluetoothStatus.setText(R.string.plaud_scan_permission);
            return;
        }
        recorderConnection.requestManualRescan();
    }

    private Runnable rescanRecorder(String device, Consumer<String> seen,
            Consumer<BleConnectionManager.ScanOutcome> finished) {
        if (!hasBluetoothScanPermission()) {
            endScan(R.string.plaud_scan_permission);
            finished.accept(BleConnectionManager.ScanOutcome.FAILED);
            return () -> {};
        }
        return beginScan(R.string.plaud_scan_reconfirming, result -> {
            if (device.equals(result.getDevice().getAddress())) {
                endScan(R.string.plaud_scan_reconfirmed);
                seen.accept(device);
            }
        }, () -> {
            endScan(R.string.plaud_scan_not_reconfirmed);
            finished.accept(BleConnectionManager.ScanOutcome.TIMED_OUT);
        }, finished);
    }

    private void adapterChanged(boolean supported, boolean enabled) {
        boolean wasEnabled = adapterEnabled;
        adapterEnabled = enabled;
        adapterSupported = supported;
        if (enabled && !wasEnabled) {
            bluetoothStatus.setText(R.string.plaud_scan_idle);
        }
        if (recorderConnection != null) {
            recorderConnection.adapterChanged(enabled);
        }
        bleFixture.adapterChanged(enabled);
        if (!enabled) {
            endScan(supported ? R.string.plaud_scan_bluetooth_off : R.string.plaud_scan_unavailable);
        } else {
            refreshScanButtons();
        }
    }

    private void clearRecorderConnection() {
        if (recorderConnection != null) {
            recorderConnection.stop();
            recorderConnection = null;
        }
    }

    private void finishScan() {
        if (sawNordic) {
            endScan(R.string.plaud_scan_nordic_only);
        } else {
            endScan(sawAdvertising ? R.string.plaud_scan_no_match : R.string.plaud_scan_no_advertisements);
        }
    }

    static boolean isPlaudAdvertisementService(String service) {
        return PLAUD_SERVICE_UUID.equalsIgnoreCase(service);
    }

    static boolean isPlaudAdvertisementName(String name) {
        if (name == null) {
            return false;
        }
        String normalized = name.trim().toLowerCase(Locale.ROOT);
        return normalized.equals("plaud") || normalized.startsWith("plaud ")
                || normalized.startsWith("plaud-") || normalized.startsWith("plaud_");
    }

    private void endScan(int status) {
        AndroidBleDiscovery previous = discovery;
        discovery = null;
        if (previous != null) {
            previous.stop();
        }
        getWindow().clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        bluetoothStatus.setText(status);
        refreshScanButtons();
    }

    private void openBluetoothSettings() {
        try {
            startActivity(new Intent(Settings.ACTION_BLUETOOTH_SETTINGS));
        } catch (ActivityNotFoundException error) {
            bluetoothStatus.setText(R.string.plaud_scan_unavailable);
        }
    }

    private void openPlaud() {
        Intent launch = getPackageManager().getLaunchIntentForPackage(PLAUD_PACKAGE);
        if (launch != null) {
            try {
                startActivity(launch);
                finish();
                return;
            } catch (ActivityNotFoundException ignored) {
            }
        }
        new AlertDialog.Builder(this)
                .setTitle(R.string.sync_plaud)
                .setMessage(R.string.plaud_app_unavailable)
                .setPositiveButton(android.R.string.ok, null)
                .show();
    }
}
