import 'dart:io' show Platform;

import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';

/// Answers that only Android has (FT-522, Р-A60).
///
/// Downloads go over an unmetered network only, and that decision belongs to
/// Android — Flutter has no such answer. The system version in an error report
/// must be the real release, not the first number in the kernel string, which
/// made a phone on Android 14 report "Android 7".
class DeviceInfo {
  DeviceInfo._();

  static const _channel = MethodChannel('apertono/device');
  static String? _release;

  @visibleForTesting
  static bool? testIsAndroid;

  static bool get _isAndroid =>
      testIsAndroid ?? (!kIsWeb && Platform.isAndroid);

  /// Ask the phone once at startup. No bridge or any failure → no version.
  static Future<void> load() async {
    try {
      _release = await _channel.invokeMethod<String>('androidRelease');
    } catch (_) {
      _release = null;
    }
  }

  /// The Android version, or null when the phone did not answer.
  static String? get release => _release;

  /// Unknown counts as metered: downloading on mobile by accident is worse.
  static Future<bool> isMetered() async {
    try {
      return await _channel.invokeMethod<bool>('isMetered') ?? true;
    } catch (_) {
      return true;
    }
  }

  /// Free space in app folder, or null when Android did not answer.
  ///
  /// The "Storage for music" step decides how much to allocate based on it (FT-529).
  static Future<int?> freeBytes() async {
    try {
      return await _channel.invokeMethod<int>('freeBytes');
    } catch (_) {
      return null;
    }
  }

  /// True when [rawUrl] points to a local/LAN host that requires
  /// `ACCESS_LOCAL_NETWORK` at runtime on Android 17+ (targetSdk 37).
  static bool isLocalServerUrl(String rawUrl) {
    final trimmed = rawUrl.trim();
    if (trimmed.isEmpty) return false;
    final withScheme = trimmed.contains('://') ? trimmed : 'https://$trimmed';
    final uri = Uri.tryParse(withScheme);
    if (uri == null || uri.host.isEmpty) return false;
    final host = uri.host.toLowerCase();
    if (host == 'localhost' ||
        host == '::1' ||
        host.endsWith('.local') ||
        host.endsWith('.lan')) {
      return true;
    }
    final parts = host.split('.');
    if (parts.length == 4) {
      final a = int.tryParse(parts[0]);
      final b = int.tryParse(parts[1]);
      final c = int.tryParse(parts[2]);
      final d = int.tryParse(parts[3]);
      if (a != null &&
          b != null &&
          c != null &&
          d != null &&
          a >= 0 &&
          a <= 255 &&
          b >= 0 &&
          b <= 255 &&
          c >= 0 &&
          c <= 255 &&
          d >= 0 &&
          d <= 255) {
        if (a == 10 || a == 127) return true;
        if (a == 192 && b == 168) return true;
        if (a == 172 && b >= 16 && b <= 31) return true;
        if (a == 169 && b == 254) return true;
      }
    }
    return false;
  }

  /// Request Android 17+ `ACCESS_LOCAL_NETWORK` runtime permission before
  /// connecting to a local/LAN server. No-op for public domains and Android <= 16.
  static Future<String> ensureLocalNetworkAccess(String rawUrl) async {
    if (!isLocalServerUrl(rawUrl) || !_isAndroid) return 'granted';
    try {
      return await _channel.invokeMethod<String>('requestLocalNetwork') ??
          'granted';
    } catch (_) {
      return 'granted';
    }
  }

  @visibleForTesting
  static void forget() {
    _release = null;
    testIsAndroid = null;
  }
}
