import 'package:flutter/material.dart';
import 'package:google_fonts/google_fonts.dart';

/// Visual language from the approved Superdesign draft
/// `a31d9c81-093a-4b46-b7d7-2cd59073ef7d` (Orchestra variation 1):
/// calm clinical white, deep forest green, large type, bottom SOS.
class OrchestraTheme {
  static const Color canvas = Color(0xFFF8FAFC);
  static const Color forest = Color(0xFF064E3B);
  static const Color forestButton = Color(0xFF065F46);
  static const Color forestSoft = Color(0xFFECFDF5);
  static const Color forestBanner = Color(0xFFD1FAE5);
  static const Color forestText = Color(0xFF065F46);
  static const Color ink = Color(0xFF0F172A);
  static const Color muted = Color(0xFF64748B);
  static const Color line = Color(0xFFE2E8F0);
  static const Color pendingBg = Color(0xFFFEF3C7);
  static const Color pendingFg = Color(0xFF92400E);
  static const Color upcomingBg = Color(0xFFF1F5F9);
  static const Color upcomingFg = Color(0xFF475569);
  static const Color sos = Color(0xFFDC2626);
  static const Color warning = Color(0xFFEA580C);

  static ThemeData material() {
    final base = ThemeData(
      useMaterial3: true,
      brightness: Brightness.light,
      colorScheme: ColorScheme.fromSeed(
        seedColor: forestButton,
        brightness: Brightness.light,
        primary: forestButton,
        surface: canvas,
      ),
      scaffoldBackgroundColor: canvas,
    );
    return base.copyWith(
      textTheme: GoogleFonts.interTextTheme(base.textTheme).apply(
        bodyColor: ink,
        displayColor: ink,
      ),
      appBarTheme: const AppBarTheme(
        backgroundColor: Colors.white,
        foregroundColor: forest,
        elevation: 0,
        scrolledUnderElevation: 0,
      ),
    );
  }
}
