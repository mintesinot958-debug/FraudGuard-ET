import 'dart:async';
import 'package:flutter/foundation.dart' show defaultTargetPlatform, kIsWeb;
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:camera/camera.dart';
import 'package:google_mlkit_barcode_scanning/google_mlkit_barcode_scanning.dart';
import 'package:google_mlkit_text_recognition/google_mlkit_text_recognition.dart';
import 'package:image_picker/image_picker.dart';
import 'package:url_launcher/url_launcher.dart';
import '../l10n.dart';
import '../services/backend_api.dart';
import '../services/fraud_engine.dart';
import '../widgets/result_card.dart';

class VerifyScreen extends StatefulWidget {
  const VerifyScreen({super.key});
  @override
  State<VerifyScreen> createState() => _VerifyScreenState();
}

class _VerifyScreenState extends State<VerifyScreen> {
  String bank = 'cbe';
  final tx = TextEditingController(), amt = TextEditingController();
  final accountNumber = TextEditingController();
  final phoneNumber = TextEditingController();
  final expectedRecipient = TextEditingController();
  final qrData = TextEditingController();
  bool busy = false;
  XFile? evidence;
  Uint8List? evidencePreview;
  Map<String, dynamic>? res;
  late Future<List<Map<String, dynamic>>> _banksFuture;
  late Future<List<Map<String, dynamic>>> _bankBrandsFuture;

  @override
  void initState() {
    super.initState();
    _banksFuture = _loadProviderChoices();
    _bankBrandsFuture = BackendApi.instance.bankBrands();
  }

  Future<List<Map<String, dynamic>>> _loadProviderChoices() async {
    List<Map<String, dynamic>> choices = [];
    try {
      final configuredBanks = await BackendApi.instance.bankProviderChoices();
      choices = configuredBanks
          .map((bank) => <String, dynamic>{
                'id': bank['id'],
                'name': bank['name'],
                'status': 'live',
                'formats': const ['configured_bank_provider'],
                'provider_name': bank['provider_name'],
                'logo_url': bank['logo_url'],
              })
          .toList();
      final dynamicProviders = await BackendApi.instance.availableProviders();
      for (final provider in dynamicProviders) {
        if (choices.any((item) => item['id'] == provider['id'])) continue;
        choices.add({
          'id': provider['id'],
          'name': provider['name'],
          'status': 'live',
          'formats': const ['registered_api'],
        });
      }
      return choices;
    } catch (_) {
      // Older backend deployments still provide the legacy provider directory.
    }
    try {
      choices = await BackendApi.instance.chekiBanks();
    } catch (_) {
      // Registered providers remain usable if the legacy directory is offline.
    }
    try {
      final dynamicProviders = await BackendApi.instance.availableProviders();
      for (final provider in dynamicProviders) {
        final choice = <String, dynamic>{
          'id': provider['id'],
          'name': provider['name'],
          'status': 'live',
          'formats': const ['registered_api'],
        };
        final existing =
            choices.indexWhere((item) => item['id'] == provider['id']);
        if (existing < 0) {
          choices.add(choice);
        } else {
          choices[existing] = choice;
        }
      }
    } catch (_) {
      // Keep showing legacy providers while provider registry is unavailable.
    }
    return choices;
  }

  @override
  void dispose() {
    tx.dispose();
    amt.dispose();
    accountNumber.dispose();
    phoneNumber.dispose();
    expectedRecipient.dispose();
    qrData.dispose();
    super.dispose();
  }

  void _snack(String m) {
    if (!mounted) return;
    ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text(m)));
  }

  void _reloadBanks() {
    setState(() => _banksFuture = _loadProviderChoices());
  }

  Future<void> _openOfficialReceipt(String url) async {
    final uri = Uri.tryParse(url);
    if (uri == null || uri.scheme != 'https' || uri.host.isEmpty) {
      _snack(L.t('unsafe_receipt_link'));
      return;
    }
    final opened = await launchUrl(uri, mode: LaunchMode.externalApplication);
    if (!opened) _snack(L.t('receipt_open_fail'));
  }

  Future<void> _openLiveScanner() async {
    if (kIsWeb) {
      await _pick(ImageSource.camera);
      return;
    }

    final result = await Navigator.of(context).push<Map<String, dynamic>>(
      MaterialPageRoute(
        builder: (_) => const LiveCameraScanner(),
        fullscreenDialog: true,
      ),
    );
    if (result == null) return;

    setState(() {
      final qrDataValue = result['qrData']?.toString();
      final txId = result['txId']?.toString();
      final amount = result['amount'];
      if (qrDataValue != null && qrDataValue.isNotEmpty) {
        qrData.text = qrDataValue;
      }
      if (txId != null && txId.isNotEmpty) {
        tx.text = txId;
      } else if (qrDataValue != null && qrDataValue.isNotEmpty) {
        tx.text = qrDataValue;
      }
      if (amount != null) {
        amt.text = amount.toString();
      }
    });
  }

  Future<void> _pick(ImageSource source) async {
    final f = await ImagePicker()
        .pickImage(source: source, imageQuality: 60, maxWidth: 1280);
    if (f == null) return;
    setState(() {
      evidence = f;
      busy = true;
    });
    try {
      evidencePreview = await f.readAsBytes();
      if (mounted) setState(() {});
      if (kIsWeb) {
        _snack(L.t('camera_evidence_ready'));
        return;
      }
      final inputImage = InputImage.fromFilePath(f.path);

      // 1. Scan for Barcodes / QR Codes
      final barcodeScanner = BarcodeScanner();
      final barcodes = await barcodeScanner.processImage(inputImage);
      await barcodeScanner.close();

      // 2. Scan for Text (OCR)
      final textRecognizer =
          TextRecognizer(script: TextRecognitionScript.latin);
      final recognizedText = await textRecognizer.processImage(inputImage);
      await textRecognizer.close();

      final p = FraudEngine.parseReceipt(recognizedText.text);

      setState(() {
        if (barcodes.isNotEmpty) {
          qrData.text =
              barcodes.first.displayValue ?? barcodes.first.rawValue ?? '';
          // If QR contains a link or ID, also put it in the TX field for convenience
          if (tx.text.isEmpty) tx.text = qrData.text;
        }
        if (p.txId != null) tx.text = p.txId!;
        if (p.amount != null) amt.text = p.amount!.toString();
      });

      if (barcodes.isEmpty && p.txId == null) {
        _snack(L.t('no_qr_receipt_id'));
      }
    } catch (e) {
      _snack(L.t('receipt_read_fail_manual'));
    } finally {
      if (mounted) setState(() => busy = false);
    }
  }

  void _showPickerOptions() {
    showModalBottomSheet(
      context: context,
      shape: const RoundedRectangleBorder(
          borderRadius: BorderRadius.vertical(top: Radius.circular(20))),
      builder: (context) => SafeArea(
        child: Wrap(
          children: [
            ListTile(
              leading: const Icon(Icons.qr_code_scanner),
              title: Text(L.t('scan_with_camera')),
              subtitle: Text(L.t('point_qr_paper_receipt')),
              onTap: () {
                Navigator.pop(context);
                _openLiveScanner();
              },
            ),
            ListTile(
              leading: const Icon(Icons.photo_library),
              title: Text(L.t('choose_screenshot')),
              subtitle: Text(L.t('select_gallery')),
              onTap: () {
                Navigator.pop(context);
                _pick(ImageSource.gallery);
              },
            ),
          ],
        ),
      ),
    );
  }

  Future<void> _check() async {
    final amountText = amt.text.trim().replaceAll(',', '');
    final amount = amountText.isEmpty ? null : double.tryParse(amountText);
    if ((tx.text.trim().isEmpty && qrData.text.trim().isEmpty) ||
        (amountText.isNotEmpty && (amount == null || amount <= 0))) {
      _snack(L.t('receipt_reference_validation'));
      return;
    }
    setState(() => busy = true);
    try {
      String? evidenceUrl;
      if (evidence != null) {
        evidenceUrl = await BackendApi.instance.uploadEvidence(evidence!);
      }
      final result = await BackendApi.instance.verifyReceipt(
        bank: bank,
        reference: tx.text.trim(),
        amount: amount,
        accountNumber:
            (bank == 'boa' || bank == 'cbe') ? accountNumber.text.trim() : null,
        phoneNumber: bank == 'cbebirr' ? phoneNumber.text.trim() : null,
        expectedRecipient: expectedRecipient.text.trim().isEmpty
            ? null
            : expectedRecipient.text.trim(),
        qrData: qrData.text.trim(),
        evidenceUrl: evidenceUrl,
      );
      if (mounted) {
        setState(() => res = result);
        final score = (result['risk_score'] as num?)?.toInt() ?? 0;
        final details = result['verification_details'] as Map<String, dynamic>?;
        final triggered =
            details?['triggered_rules'] as List<dynamic>? ?? const [];
        if (score >= 20 || triggered.isNotEmpty) {
          ScaffoldMessenger.of(context).showSnackBar(
            SnackBar(
                content: Text(
                    'Suspicious payment activity detected (risk $score/100). Review the triggered rules below.')),
          );
        }
      }
    } on ApiException catch (error) {
      _snack(error.message);
    } on FormatException {
      _snack(L.t('server_invalid_response'));
    } catch (_) {
      _snack(L.t('unexpected_error_retry'));
    } finally {
      if (mounted) setState(() => busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final r = res;
    final verified = r?['verification_status'] == 'verified';
    final riskScore = r == null ? 0 : (r['risk_score'] as num).toInt();
    final verificationDetails =
        r?['verification_details'] as Map<String, dynamic>? ?? {};
    final externalStatus =
        verificationDetails['verification_status'] as String?;

    final (label, color) = r == null
        ? ('', Colors.grey)
        : (
            verified
                ? L.t('verified')
                : switch (externalStatus) {
                    'pending' => 'Pending at provider',
                    'unable_to_verify' => 'Unable to verify externally',
                    'connection_error' => 'Provider connection error',
                    _ => L.t('unverified'),
                  },
            verified
                ? Colors.green
                : externalStatus == 'pending'
                    ? Colors.orange
                    : Colors.red
          );
    final reasons = r == null
        ? <String>[]
        : (r['reasons'] as List<dynamic>)
            .map((item) => L.reason(item.toString()))
            .toList();
    for (final field in const [
      ('amount', 'bank_amount'),
      ('senderName', 'sender'),
      ('receiverName', 'receiver'),
      ('date', 'receipt_date'),
      ('sourceUrl', 'bank_source'),
    ]) {
      final value = verificationDetails[field.$1];
      if (value != null && value.toString().isNotEmpty) {
        reasons.add('${L.t(field.$2)}: $value');
      }
    }
    final source = verificationDetails['source'];
    if (source is Map<String, dynamic> && source['provider'] != null) {
      reasons.add(
        '${L.t('verification_source_label')}: ${source['provider']}',
      );
    }
    final checkedAt = verificationDetails['checked_at'];
    if (checkedAt is String && checkedAt.isNotEmpty) {
      reasons.add('${L.t('verification_checked_label')}: $checkedAt');
    }
    final confidence = verificationDetails['confidence'];
    if (confidence is Map<String, dynamic>) {
      final level = confidence['level']?.toString();
      final score = confidence['score'];
      if (level != null) {
        reasons.add(
          '${L.t('evidence_confidence_label')}: $level${score is num ? ' ($score/100)' : ''}',
        );
      }
    }
    final recipientVerification = verificationDetails['recipient_verification'];
    if (recipientVerification is Map<String, dynamic>) {
      reasons.add(
        'Recipient check: ${recipientVerification['status']}'
        '${recipientVerification['actual_recipient'] == null ? '' : ' • ${recipientVerification['actual_recipient']}'}',
      );
    }
    final manipulationAnalysis =
        verificationDetails['receipt_manipulation_analysis'];
    if (manipulationAnalysis is Map<String, dynamic>) {
      final analysisStatus = manipulationAnalysis['status'];
      reasons.add(
        '${L.t('receipt_manipulation_analysis')}: '
        '${L.t(switch (analysisStatus) {
          'review_recommended' => 'receipt_analysis_review',
          'no_obvious_signals' => 'receipt_analysis_no_signals',
          _ => 'receipt_analysis_unavailable',
        })}',
      );
      final signals = manipulationAnalysis['signals'];
      if (signals is List) {
        for (final signal in signals) {
          final signalKey = switch (signal) {
            'editing_software_metadata' => 'receipt_analysis_editor_metadata',
            'data_after_image_end' => 'receipt_analysis_trailing_data',
            _ => null,
          };
          if (signalKey != null) reasons.add(L.t(signalKey));
        }
      }
      reasons.add(L.t('receipt_analysis_caveat'));
    }

    return SingleChildScrollView(
      padding: const EdgeInsets.all(20),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Text(
            L.t('verify_payment_receipt'),
            style: theme.textTheme.headlineSmall
                ?.copyWith(fontWeight: FontWeight.bold),
          ),
          const SizedBox(height: 8),
          Text(
            L.t('verify_receipt_desc'),
            style: theme.textTheme.bodyMedium
                ?.copyWith(color: theme.colorScheme.onSurfaceVariant),
          ),
          const SizedBox(height: 12),
          Card(
            color: theme.colorScheme.errorContainer,
            child: Padding(
              padding: EdgeInsets.all(12),
              child: Row(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Icon(Icons.wifi_outlined),
                  SizedBox(width: 10),
                  Expanded(
                    child: Text(L.t('receipt_verification_note')),
                  ),
                ],
              ),
            ),
          ),
          const SizedBox(height: 12),
          FutureBuilder<List<Map<String, dynamic>>>(
            future: _bankBrandsFuture,
            builder: (context, snapshot) {
              if (!snapshot.hasData) return const SizedBox.shrink();
              final brands = snapshot.data!;
              if (brands.isEmpty) return const SizedBox.shrink();
              return _AnimatedBankProviderTicker(providers: brands);
            },
          ),
          const SizedBox(height: 12),
          Card(
            color: theme.colorScheme.primaryContainer.withValues(alpha: 0.3),
            child: InkWell(
              onTap: busy ? null : _showPickerOptions,
              borderRadius: BorderRadius.circular(20),
              child: Padding(
                padding: const EdgeInsets.all(24),
                child: Column(
                  children: [
                    Icon(Icons.qr_code_scanner,
                        size: 48, color: theme.colorScheme.primary),
                    const SizedBox(height: 12),
                    Text(
                      L.t('pick_image'),
                      style: theme.textTheme.titleMedium?.copyWith(
                        color: theme.colorScheme.primary,
                        fontWeight: FontWeight.bold,
                      ),
                    ),
                    const SizedBox(height: 4),
                    Text(L.t('point_camera_qr_receipt_text'),
                        style: theme.textTheme.bodySmall,
                        textAlign: TextAlign.center),
                  ],
                ),
              ),
            ),
          ),
          if (evidencePreview != null) ...[
            const SizedBox(height: 12),
            Card(
              clipBehavior: Clip.antiAlias,
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  AspectRatio(
                    aspectRatio: 16 / 9,
                    child: Image.memory(
                      evidencePreview!,
                      fit: BoxFit.cover,
                    ),
                  ),
                  ListTile(
                    leading: const Icon(Icons.verified_user_outlined),
                    title: Text(L.t('camera_evidence_ready')),
                    subtitle: Text(L.t('camera_evidence_upload_note')),
                  ),
                ],
              ),
            ),
          ],
          if (busy)
            const Padding(
                padding: EdgeInsets.symmetric(vertical: 16),
                child: LinearProgressIndicator()),
          const SizedBox(height: 24),
          Text(
            L.t('transaction_details'),
            style: theme.textTheme.titleMedium
                ?.copyWith(fontWeight: FontWeight.bold),
          ),
          const SizedBox(height: 16),
          FutureBuilder<List<Map<String, dynamic>>>(
            future: _banksFuture,
            builder: (context, snapshot) {
              if (snapshot.hasError) {
                return Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(L.t('bank_load_fail'),
                        style: TextStyle(color: theme.colorScheme.error)),
                    const SizedBox(height: 8),
                    OutlinedButton.icon(
                        onPressed: _reloadBanks,
                        icon: const Icon(Icons.refresh),
                        label: Text(L.t('retry'))),
                  ],
                );
              }
              if (!snapshot.hasData) return const LinearProgressIndicator();
              final banks = snapshot.data!.where((item) {
                final formats = item['formats'];
                return item['status'] == 'live' &&
                    formats is List &&
                    formats.isNotEmpty;
              }).toList();
              if (banks.isEmpty) return Text(L.t('no_banks_supported'));
              if (!banks.any((item) => item['id'] == bank)) {
                bank = banks.first['id'] as String;
              }

              return DropdownButtonFormField<String>(
                initialValue: bank,
                decoration: InputDecoration(
                    labelText: L.t('bank_provider'),
                    prefixIcon: Icon(Icons.account_balance)),
                items: banks
                    .map((item) => DropdownMenuItem(
                        value: item['id'] as String,
                        child: Text('${item['name']}')))
                    .toList(),
                onChanged: (v) {
                  if (v != null) setState(() => bank = v);
                },
              );
            },
          ),
          const SizedBox(height: 16),
          TextField(
              controller: tx,
              decoration: InputDecoration(
                  labelText: L.t('receipt_id_link'),
                  prefixIcon: Icon(Icons.link))),
          const SizedBox(height: 16),
          if (qrData.text.isNotEmpty) ...[
            TextField(
                controller: qrData,
                decoration: InputDecoration(
                    labelText: L.t('scanned_qr_data'),
                    prefixIcon: Icon(Icons.qr_code))),
            const SizedBox(height: 16),
          ],
          TextField(
              controller: amt,
              keyboardType: TextInputType.number,
              decoration: InputDecoration(
                  labelText: '${L.t('amount')} (ETB)',
                  prefixIcon: Icon(Icons.payments_outlined))),
          if (bank == 'boa' || bank == 'cbe' || bank == 'cbebirr') ...[
            const SizedBox(height: 16),
            if (bank == 'cbebirr')
              TextField(
                  controller: phoneNumber,
                  decoration: InputDecoration(
                      labelText: L.t('payer_phone'),
                      prefixIcon: const Icon(Icons.phone)))
            else
              TextField(
                  controller: accountNumber,
                  decoration: InputDecoration(
                      labelText: L.t('partial_account_number'),
                      prefixIcon: Icon(Icons.numbers))),
          ],
          const SizedBox(height: 16),
          TextField(
            controller: expectedRecipient,
            decoration: InputDecoration(
              labelText: L.t('expected_recipient'),
              helperText: L.t('recipient_verification_note'),
              prefixIcon: const Icon(Icons.person_search_outlined),
            ),
          ),
          const SizedBox(height: 24),
          FilledButton.icon(
              onPressed: busy ? null : _check,
              icon: const Icon(Icons.verified),
              label: Text(L.t('check').toUpperCase())),
          const SizedBox(height: 24),
          if (r != null) ...[
            ResultCard(
              title: '$label • ${switch (r['risk_level']) {
                'low' => L.t('low'),
                'medium' => L.t('medium'),
                'high' => L.t('high'),
                _ => r['risk_level'],
              }}'
                  .toUpperCase(),
              color: color,
              score: riskScore,
              reasons: reasons,
              footer: verificationDetails['fallbackUrl'] is String
                  ? L.t('verification_link_available')
                  : null,
            ),
            if (verificationDetails['fallbackUrl'] is String)
              Padding(
                padding: const EdgeInsets.only(top: 8),
                child: OutlinedButton.icon(
                  onPressed: () => _openOfficialReceipt(
                      verificationDetails['fallbackUrl'] as String),
                  icon: const Icon(Icons.open_in_new),
                  label: Text(L.t('view_official_receipt')),
                ),
              ),
          ],
          const SizedBox(height: 40),
        ],
      ),
    );
  }
}

class _AnimatedBankProviderTicker extends StatefulWidget {
  final List<Map<String, dynamic>> providers;

  const _AnimatedBankProviderTicker({required this.providers});

  @override
  State<_AnimatedBankProviderTicker> createState() =>
      _AnimatedBankProviderTickerState();
}

class _AnimatedBankProviderTickerState
    extends State<_AnimatedBankProviderTicker> {
  int _index = 0;
  Timer? _timer;

  @override
  void initState() {
    super.initState();
    if (widget.providers.length > 1) {
      _timer = Timer.periodic(const Duration(seconds: 2), (_) {
        if (!mounted) return;
        setState(() => _index = (_index + 1) % widget.providers.length);
      });
    }
  }

  @override
  void didUpdateWidget(covariant _AnimatedBankProviderTicker oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (widget.providers.isNotEmpty) {
      _index %= widget.providers.length;
    }
    if (widget.providers.length > 1 && _timer == null) {
      _timer = Timer.periodic(const Duration(seconds: 2), (_) {
        if (!mounted) return;
        setState(() => _index = (_index + 1) % widget.providers.length);
      });
    } else if (widget.providers.length <= 1) {
      _timer?.cancel();
      _timer = null;
    }
  }

  @override
  void dispose() {
    _timer?.cancel();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final provider = widget.providers[_index];
    final name = provider['bank_name']?.toString() ?? L.t('bank_provider');
    final bankSlug = provider['bank_slug']?.toString() ?? '';
    final initials = _bankInitials(bankSlug, name);
    final logoAsset = _bankLogoAsset(bankSlug, name);
    final logoUrl = provider['logo_url']?.toString();

    Widget initialsBadge() => Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            CircleAvatar(
              backgroundColor: theme.colorScheme.primary,
              child: Text(
                initials,
                style: TextStyle(
                  color: theme.colorScheme.onPrimary,
                  fontWeight: FontWeight.bold,
                ),
              ),
            ),
            const SizedBox(width: 12),
            Flexible(
              child: Text(
                name,
                overflow: TextOverflow.ellipsis,
                style: theme.textTheme.titleMedium,
              ),
            ),
          ],
        );
    final logo = logoUrl != null && logoUrl.isNotEmpty
        ? Image.network(
            _providerLogoUrl(logoUrl),
            width: 168,
            height: 48,
            fit: BoxFit.contain,
            errorBuilder: (_, __, ___) => initialsBadge(),
          )
        : logoAsset == null
            ? initialsBadge()
            : Image.asset(
                logoAsset,
                width: 168,
                height: 48,
                fit: BoxFit.contain,
                errorBuilder: (_, __, ___) => initialsBadge(),
              );

    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        Text(
          L.t('supported_banks_providers'),
          style: theme.textTheme.labelLarge,
        ),
        const SizedBox(height: 8),
        SizedBox(
          height: 68,
          child: Center(
            child: AnimatedSwitcher(
              duration: const Duration(milliseconds: 550),
              transitionBuilder: (child, animation) {
                final slide = Tween<Offset>(
                  begin: const Offset(0.25, 0),
                  end: Offset.zero,
                ).animate(
                  CurvedAnimation(
                    parent: animation,
                    curve: Curves.easeOutCubic,
                  ),
                );
                return FadeTransition(
                  opacity: animation,
                  child: SlideTransition(position: slide, child: child),
                );
              },
              child: Container(
                key: ValueKey(bankSlug.isEmpty ? name : bankSlug),
                padding:
                    const EdgeInsets.symmetric(horizontal: 16, vertical: 8),
                decoration: BoxDecoration(
                  color: theme.colorScheme.primaryContainer.withValues(
                    alpha: 0.45,
                  ),
                  border: Border.all(color: theme.colorScheme.outlineVariant),
                  borderRadius: BorderRadius.circular(18),
                ),
                child: logo,
              ),
            ),
          ),
        ),
      ],
    );
  }
}

String _providerLogoUrl(String path) {
  final uri = Uri.tryParse(path);
  if (uri != null && uri.hasScheme) return path;
  return '${BackendApi.baseUrl}$path';
}

String? _bankLogoAsset(String id, String name) {
  if (id.toLowerCase() == 'nib' ||
      name.toLowerCase().contains('nib international bank')) {
    return 'assets/bank_logos/nib_international_bank.png';
  }
  return null;
}

String _bankInitials(String id, String name) {
  final normalizedName = name.toLowerCase();
  if (id == 'cbe' ||
      id == 'cbebirr' ||
      normalizedName.contains('commercial bank of ethiopia')) {
    return 'CBE';
  }
  if (id == 'boa' || normalizedName.contains('bank of abyssinia')) {
    return 'BOA';
  }

  final words = name
      .split(RegExp(r'[^A-Za-z0-9]+'))
      .where((word) =>
          word.isNotEmpty &&
          !const {'of', 'the', 'and'}.contains(word.toLowerCase()))
      .take(3)
      .toList();
  if (words.length == 1) {
    final word = words.single;
    return word.substring(0, word.length < 3 ? word.length : 3).toUpperCase();
  }
  return words.map((word) => word[0]).join().toUpperCase();
}

class LiveCameraScanner extends StatefulWidget {
  const LiveCameraScanner({super.key});

  @override
  State<LiveCameraScanner> createState() => _LiveCameraScannerState();
}

class _LiveCameraScannerState extends State<LiveCameraScanner> {
  CameraController? _controller;
  final BarcodeScanner _barcodeScanner = BarcodeScanner();
  final TextRecognizer _textRecognizer =
      TextRecognizer(script: TextRecognitionScript.latin);
  bool _initializing = true;
  bool _processing = false;
  String? _error;
  DateTime _lastOcrAt = DateTime.fromMillisecondsSinceEpoch(0);

  @override
  void initState() {
    super.initState();
    _initialize();
  }

  Future<void> _initialize() async {
    try {
      final cameras = await availableCameras();
      if (cameras.isEmpty) {
        throw Exception('No camera available');
      }
      final backCamera = cameras.firstWhere(
        (camera) => camera.lensDirection == CameraLensDirection.back,
        orElse: () => cameras.first,
      );
      final platform = defaultTargetPlatform;
      if (platform != TargetPlatform.android &&
          platform != TargetPlatform.iOS) {
        throw UnsupportedError(
          'Live scanning is supported on Android and iOS only.',
        );
      }
      final controller = CameraController(
        backCamera,
        ResolutionPreset.high,
        enableAudio: false,
        imageFormatGroup: platform == TargetPlatform.android
            ? ImageFormatGroup.nv21
            : ImageFormatGroup.bgra8888,
      );
      await controller.initialize();
      if (!mounted) {
        await controller.dispose();
        return;
      }
      setState(() {
        _controller = controller;
        _initializing = false;
      });
      await controller.startImageStream(_processFrame);
    } catch (error) {
      debugPrint('Live camera initialization failed: $error');
      if (mounted) {
        setState(() {
          _initializing = false;
          _error =
              'Could not start the camera. Check camera permission and try again.';
        });
      }
    }
  }

  static const _orientations = {
    DeviceOrientation.portraitUp: 0,
    DeviceOrientation.landscapeLeft: 90,
    DeviceOrientation.portraitDown: 180,
    DeviceOrientation.landscapeRight: 270,
  };

  InputImageRotation? _rotationForCamera() {
    final controller = _controller;
    if (controller == null) return null;
    final sensorOrientation = controller.description.sensorOrientation;
    if (defaultTargetPlatform == TargetPlatform.iOS) {
      return InputImageRotationValue.fromRawValue(sensorOrientation);
    }
    if (defaultTargetPlatform != TargetPlatform.android) return null;

    var rotationCompensation =
        _orientations[controller.value.deviceOrientation];
    if (rotationCompensation == null) return null;
    if (controller.description.lensDirection == CameraLensDirection.front) {
      rotationCompensation = (sensorOrientation + rotationCompensation) % 360;
    } else {
      rotationCompensation =
          (sensorOrientation - rotationCompensation + 360) % 360;
    }
    return InputImageRotationValue.fromRawValue(rotationCompensation);
  }

  InputImage? _inputImageFromFrame(CameraImage image) {
    final format = InputImageFormatValue.fromRawValue(image.format.raw);
    final rotation = _rotationForCamera();
    if (format == null ||
        rotation == null ||
        (defaultTargetPlatform == TargetPlatform.android &&
            format != InputImageFormat.nv21) ||
        (defaultTargetPlatform == TargetPlatform.iOS &&
            format != InputImageFormat.bgra8888) ||
        image.planes.length != 1) {
      return null;
    }
    final plane = image.planes.first;
    return InputImage.fromBytes(
      bytes: plane.bytes,
      metadata: InputImageMetadata(
        size: Size(image.width.toDouble(), image.height.toDouble()),
        rotation: rotation,
        format: format,
        bytesPerRow: plane.bytesPerRow,
      ),
    );
  }

  Future<void> _processFrame(CameraImage image) async {
    if (_processing || !mounted || _error != null) return;
    _processing = true;
    try {
      final inputImage = _inputImageFromFrame(image);
      if (inputImage == null) {
        throw const FormatException(
          'Camera returned an unsupported image format for ML Kit.',
        );
      }

      final barcodes = await _barcodeScanner.processImage(inputImage);
      if (barcodes.isNotEmpty) {
        final value =
            barcodes.first.displayValue ?? barcodes.first.rawValue ?? '';
        if (value.isNotEmpty) {
          await _controller?.stopImageStream();
          if (mounted) {
            Navigator.of(context).pop({
              'qrData': value,
              'txId': value,
              'amount': null,
            });
          }
          return;
        }
      }

      final now = DateTime.now();
      if (now.difference(_lastOcrAt).inMilliseconds < 800) return;
      _lastOcrAt = now;
      final recognized = await _textRecognizer.processImage(inputImage);
      final parsed = FraudEngine.parseReceipt(recognized.text);
      if (parsed.txId != null || parsed.amount != null) {
        await _controller?.stopImageStream();
        if (mounted) {
          Navigator.of(context).pop({
            'qrData': '',
            'txId': parsed.txId,
            'amount': parsed.amount,
          });
        }
      }
    } catch (error) {
      debugPrint('Live camera frame processing failed: $error');
      if (mounted) {
        setState(() {
          _error =
              'Could not process camera frames. Close the scanner and retry.';
        });
      }
      final controller = _controller;
      if (controller?.value.isStreamingImages == true) {
        try {
          await controller!.stopImageStream();
        } catch (stopError) {
          debugPrint('Could not stop the camera image stream: $stopError');
        }
      }
    } finally {
      _processing = false;
    }
  }

  @override
  void dispose() {
    _controller?.dispose();
    _barcodeScanner.close();
    _textRecognizer.close();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final controller = _controller;
    return Scaffold(
      backgroundColor: Colors.black,
      appBar: AppBar(
        title: const Text('Live QR / Receipt Scan'),
        backgroundColor: Colors.black,
        foregroundColor: Colors.white,
      ),
      body: _initializing
          ? const Center(child: CircularProgressIndicator())
          : _error != null
              ? Center(
                  child: Padding(
                    padding: const EdgeInsets.all(24),
                    child: Text(
                      _error!,
                      style: const TextStyle(color: Colors.white),
                      textAlign: TextAlign.center,
                    ),
                  ),
                )
              : controller != null && controller.value.isInitialized
                  ? Stack(
                      fit: StackFit.expand,
                      children: [
                        CameraPreview(controller),
                        Center(
                          child: Container(
                            width: 280,
                            height: 360,
                            decoration: BoxDecoration(
                              border: Border.all(
                                color: Colors.white,
                                width: 2,
                              ),
                              borderRadius: BorderRadius.circular(16),
                            ),
                          ),
                        ),
                        Positioned(
                          left: 24,
                          right: 24,
                          bottom: 32,
                          child: FilledButton(
                            onPressed: () => Navigator.of(context).pop(),
                            child: const Text('Cancel'),
                          ),
                        ),
                      ],
                    )
                  : const SizedBox.shrink(),
    );
  }
}
