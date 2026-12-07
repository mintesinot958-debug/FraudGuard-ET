import 'dart:convert';
import 'dart:typed_data';

import 'package:flutter/material.dart';
import 'package:image_picker/image_picker.dart';

import '../services/backend_api.dart';

class ApiProviderManagementScreen extends StatefulWidget {
  const ApiProviderManagementScreen({super.key});

  @override
  State<ApiProviderManagementScreen> createState() =>
      _ApiProviderManagementScreenState();
}

class _ApiProviderManagementScreenState
    extends State<ApiProviderManagementScreen> {
  bool _loading = true;
  List<Map<String, dynamic>> _providers = [];
  List<Map<String, dynamic>> _bankConfigs = [];
  List<Map<String, dynamic>> _bankBrands = [];
  List<Map<String, dynamic>> _history = [];
  Map<String, dynamic> _stats = {};
  int? _providerFilter;
  String? _statusFilter;
  DateTime? _dateFrom;
  DateTime? _dateTo;
  String? _error;
  String? _bankBrandError;

  @override
  void initState() {
    super.initState();
    _refresh();
  }

  Future<void> _refresh() async {
    setState(() {
      _loading = true;
      _error = null;
      _bankBrandError = null;
    });
    try {
      final values = await Future.wait([
        BackendApi.instance.apiProviders(),
        BackendApi.instance.bankProviderConfigs(),
        BackendApi.instance.apiProviderStats(),
        BackendApi.instance.apiVerificationHistory(
          providerId: _providerFilter,
          status: _statusFilter,
          dateFrom: _dateFrom,
          dateTo: _dateTo,
        ),
      ]);
      List<Map<String, dynamic>> bankBrands = [];
      String? bankBrandError;
      try {
        bankBrands = await BackendApi.instance.bankBrands(admin: true);
      } on ApiException catch (error) {
        bankBrandError = error.message;
      }
      if (!mounted) return;
      setState(() {
        _providers = values[0] as List<Map<String, dynamic>>;
        _bankConfigs = values[1] as List<Map<String, dynamic>>;
        _bankBrands = bankBrands;
        _bankBrandError = bankBrandError;
        _stats = values[2] as Map<String, dynamic>;
        _history = values[3] as List<Map<String, dynamic>>;
        _loading = false;
      });
    } catch (error) {
      if (mounted) {
        setState(() {
          _error = error.toString();
          _loading = false;
        });
      }
    }
  }

  Map<String, Object?> _editablePayload(Map<String, dynamic> provider,
          {required bool active}) =>
      {
        'name': provider['name'],
        'provider_type': provider['provider_type'],
        'base_url': provider['base_url'],
        'verification_endpoint': provider['verification_endpoint'],
        'token_endpoint': provider['token_endpoint'],
        'auth_type': provider['auth_type'],
        'api_key_header': provider['api_key_header'],
        'request_method': provider['request_method'],
        'request_format': provider['request_format'],
        'request_mapping': provider['request_mapping'] ?? <String, String>{},
        'response_mapping': provider['response_mapping'] ?? <String, String>{},
        'timeout_seconds': provider['timeout_seconds'],
        'active': active,
      };

  Future<void> _toggleActive(Map<String, dynamic> provider, bool active) async {
    try {
      await BackendApi.instance.saveApiProvider(
        _editablePayload(provider, active: active),
        id: provider['id'] as int,
      );
      await _refresh();
    } catch (error) {
      _toast(error.toString());
    }
  }

  Future<void> _test(Map<String, dynamic> provider) async {
    try {
      final result =
          await BackendApi.instance.testApiProvider(provider['id'] as int);
      await _refresh();
      if (!mounted) return;
      final reachable = result['status'] == 'reachable';
      _toast('${result['message']}',
          color: reachable ? Colors.green : Colors.orange);
    } catch (error) {
      _toast(error.toString());
    }
  }

  Future<void> _saveBankConfig(
      Map<String, dynamic> config, int providerId, bool enabled) async {
    try {
      await BackendApi.instance.saveBankProviderConfig(
        config['bank_slug'].toString(),
        providerId,
        enabled,
      );
      await _refresh();
    } catch (error) {
      _toast(error.toString());
    }
  }

  Future<void> _assignBankProvider(Map<String, dynamic> brand) async {
    final activeProviders =
        _providers.where((provider) => provider['active'] == true).toList();
    if (activeProviders.isEmpty) {
      _toast(
          'Add and activate an API provider before assigning one to a bank.');
      return;
    }

    final providerId = await showDialog<int>(
      context: context,
      builder: (dialogContext) {
        int selectedId = activeProviders.first['id'] as int;
        return StatefulBuilder(
          builder: (context, setDialogState) => AlertDialog(
            title: Text('Configure ${brand['bank_name']} verification'),
            content: DropdownButtonFormField<int>(
              initialValue: selectedId,
              decoration: const InputDecoration(
                labelText: 'Active verification provider',
              ),
              items: activeProviders
                  .map(
                    (provider) => DropdownMenuItem<int>(
                      value: provider['id'] as int,
                      child: Text(provider['name'].toString()),
                    ),
                  )
                  .toList(),
              onChanged: (value) {
                if (value != null) {
                  setDialogState(() => selectedId = value);
                }
              },
            ),
            actions: [
              TextButton(
                onPressed: () => Navigator.pop(dialogContext),
                child: const Text('Cancel'),
              ),
              FilledButton(
                onPressed: () => Navigator.pop(dialogContext, selectedId),
                child: const Text('Assign provider'),
              ),
            ],
          ),
        );
      },
    );
    if (providerId == null) return;

    try {
      await BackendApi.instance.createBankProviderConfig(
        bankSlug: brand['bank_slug'].toString(),
        bankName: brand['bank_name'].toString(),
        providerId: providerId,
        enabled: true,
      );
      await _refresh();
      _toast('Verification provider assigned.');
    } catch (error) {
      _toast(error.toString());
    }
  }

  Future<void> _editBank([Map<String, dynamic>? config]) async {
    final slug = TextEditingController(
      text: config?['bank_slug']?.toString() ?? '',
    );
    final name = TextEditingController(
      text: config?['bank_name']?.toString() ?? '',
    );
    XFile? logoFile;
    Uint8List? logoPreview;
    String? validationError;

    try {
      final values = await showDialog<Map<String, Object?>>(
        context: context,
        builder: (dialogContext) => StatefulBuilder(
          builder: (context, setDialogState) => AlertDialog(
            title: Text(
                config == null ? 'Add bank branding' : 'Edit bank branding'),
            content: SizedBox(
              width: 520,
              child: SingleChildScrollView(
                child: Column(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    if (validationError != null)
                      Padding(
                        padding: const EdgeInsets.only(bottom: 8),
                        child: Text(
                          validationError!,
                          style: TextStyle(
                            color: Theme.of(context).colorScheme.error,
                          ),
                        ),
                      ),
                    if (config == null)
                      TextField(
                        controller: slug,
                        decoration: const InputDecoration(
                          labelText: 'Bank ID',
                          helperText: 'Unique lowercase ID, e.g. new-bank',
                        ),
                      ),
                    TextField(
                      controller: name,
                      decoration: const InputDecoration(
                        labelText: 'Bank display name',
                      ),
                    ),
                    const SizedBox(height: 12),
                    if (logoPreview != null)
                      Padding(
                        padding: const EdgeInsets.only(bottom: 8),
                        child: Image.memory(
                          logoPreview!,
                          width: 180,
                          height: 72,
                          fit: BoxFit.contain,
                        ),
                      )
                    else if (config?['logo_url'] is String)
                      Padding(
                        padding: const EdgeInsets.only(bottom: 8),
                        child: Image.network(
                          _bankLogoUrl(config!['logo_url'] as String),
                          width: 180,
                          height: 72,
                          fit: BoxFit.contain,
                          errorBuilder: (_, __, ___) =>
                              const Icon(Icons.broken_image_outlined),
                        ),
                      ),
                    OutlinedButton.icon(
                      onPressed: () async {
                        final selected = await ImagePicker().pickImage(
                          source: ImageSource.gallery,
                          imageQuality: 90,
                        );
                        if (selected == null) return;
                        final bytes = await selected.readAsBytes();
                        setDialogState(() {
                          logoFile = selected;
                          logoPreview = bytes;
                        });
                      },
                      icon: const Icon(Icons.upload_file),
                      label: Text(
                        logoFile == null ? 'Choose bank logo' : 'Change logo',
                      ),
                    ),
                  ],
                ),
              ),
            ),
            actions: [
              TextButton(
                onPressed: () => Navigator.pop(dialogContext),
                child: const Text('Cancel'),
              ),
              FilledButton(
                onPressed: () {
                  final bankSlug = slug.text.trim().toLowerCase();
                  final bankName = name.text.trim();
                  if (config == null &&
                      !RegExp(r'^[a-z0-9][a-z0-9-]{1,39}$')
                          .hasMatch(bankSlug)) {
                    setDialogState(
                      () => validationError =
                          'Use a unique ID with lowercase letters, numbers, or hyphens.',
                    );
                    return;
                  }
                  if (bankName.isEmpty || bankName.length > 100) {
                    setDialogState(
                      () => validationError =
                          'Enter a bank name of 1 to 100 characters.',
                    );
                    return;
                  }
                  Navigator.pop(dialogContext, {
                    'bank_slug': bankSlug,
                    'bank_name': bankName,
                  });
                },
                child: Text(
                    config == null ? 'Add bank branding' : 'Save branding'),
              ),
            ],
          ),
        ),
      );
      if (values == null) return;

      final bankSlug = values['bank_slug']! as String;
      if (config == null) {
        await BackendApi.instance.createBankBrand(
          bankSlug: bankSlug,
          bankName: values['bank_name']! as String,
        );
      } else {
        await BackendApi.instance.updateBankBrand(
          bankSlug,
          values['bank_name']! as String,
        );
      }
      if (logoFile != null) {
        await BackendApi.instance.uploadBankBrandLogo(bankSlug, logoFile!);
      }
      await _refresh();
      _toast(
          config == null ? 'Bank branding added.' : 'Bank branding updated.');
    } catch (error) {
      await _refresh();
      _toast(error.toString());
    } finally {
      slug.dispose();
      name.dispose();
    }
  }

  String _bankLogoUrl(String path) {
    final uri = Uri.tryParse(path);
    if (uri != null && uri.hasScheme) return path;
    return '${BackendApi.baseUrl}$path';
  }

  Future<void> _delete(Map<String, dynamic> provider) async {
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: const Text('Delete provider?'),
        content: Text(
            'Remove ${provider['name']} configuration? Verification history is retained.'),
        actions: [
          TextButton(
              onPressed: () => Navigator.pop(context, false),
              child: const Text('Cancel')),
          FilledButton(
              onPressed: () => Navigator.pop(context, true),
              child: const Text('Delete')),
        ],
      ),
    );
    if (confirmed != true) return;
    try {
      await BackendApi.instance.deleteApiProvider(provider['id'] as int);
      await _refresh();
    } catch (error) {
      _toast(error.toString());
    }
  }

  Future<void> _chooseDate({required bool from}) async {
    final now = DateTime.now();
    final selected = await showDatePicker(
      context: context,
      initialDate: (from ? _dateFrom : _dateTo) ?? now,
      firstDate: DateTime(now.year - 10),
      lastDate: DateTime(now.year + 1),
    );
    if (selected == null) return;
    setState(() {
      if (from) {
        _dateFrom = DateTime(selected.year, selected.month, selected.day);
      } else {
        _dateTo =
            DateTime(selected.year, selected.month, selected.day, 23, 59, 59);
      }
    });
    _refresh();
  }

  Map<String, String> _mapping(String raw, String label) {
    final decoded = jsonDecode(raw);
    if (decoded is! Map<String, dynamic> ||
        decoded.values.any((v) => v is! String)) {
      throw FormatException('$label must be a JSON object with string values.');
    }
    return decoded.map((key, value) => MapEntry(key, value as String));
  }

  Future<void> _edit([Map<String, dynamic>? item]) async {
    final name = TextEditingController(text: item?['name'] ?? '');
    final base = TextEditingController(text: item?['base_url'] ?? '');
    final endpoint = TextEditingController(
        text: item?['verification_endpoint'] ?? '/v1/transactions/verify');
    final tokenEndpoint =
        TextEditingController(text: item?['token_endpoint'] ?? '');
    final apiKey = TextEditingController();
    final apiSecret = TextEditingController();
    final header =
        TextEditingController(text: item?['api_key_header'] ?? 'X-API-Key');
    final requestMap = TextEditingController(
        text: jsonEncode(item?['request_mapping'] ??
            {'reference': 'reference', 'amount': 'amount'}));
    final responseMap = TextEditingController(
        text: jsonEncode(item?['response_mapping'] ??
            {
              'status': 'status',
              'reference': 'reference',
              'amount': 'amount'
            }));
    String type = item?['provider_type'] ?? 'bank';
    String auth = item?['auth_type'] ?? 'none';
    String method = item?['request_method'] ?? 'POST';
    String format = item?['request_format'] ?? 'JSON';
    int timeout = (item?['timeout_seconds'] as num?)?.toInt() ?? 10;
    bool active = item?['active'] == true;
    String? validationError;
    try {
      final value = await showDialog<Map<String, Object?>>(
        context: context,
        builder: (dialogContext) => StatefulBuilder(
          builder: (context, setDialogState) => AlertDialog(
            title:
                Text(item == null ? 'Add API provider' : 'Edit API provider'),
            content: SizedBox(
              width: 540,
              child: SingleChildScrollView(
                child: Column(mainAxisSize: MainAxisSize.min, children: [
                  if (validationError != null)
                    Padding(
                      padding: const EdgeInsets.only(bottom: 8),
                      child: Text(validationError!,
                          style: TextStyle(
                              color: Theme.of(context).colorScheme.error)),
                    ),
                  TextField(
                      controller: name,
                      decoration:
                          const InputDecoration(labelText: 'Provider name')),
                  DropdownButtonFormField<String>(
                      initialValue: type,
                      decoration:
                          const InputDecoration(labelText: 'Provider type'),
                      items: const [
                        DropdownMenuItem(value: 'bank', child: Text('Bank')),
                        DropdownMenuItem(
                            value: 'mobile_money', child: Text('Mobile Money')),
                        DropdownMenuItem(
                            value: 'payment_gateway',
                            child: Text('Payment Gateway')),
                      ],
                      onChanged: (v) => setDialogState(() => type = v ?? type)),
                  TextField(
                      controller: base,
                      decoration: const InputDecoration(
                          labelText: 'API Base URL (HTTPS)')),
                  TextField(
                      controller: endpoint,
                      decoration: const InputDecoration(
                          labelText: 'Verification endpoint path')),
                  DropdownButtonFormField<String>(
                      initialValue: auth,
                      decoration:
                          const InputDecoration(labelText: 'Authentication'),
                      items: const [
                        DropdownMenuItem(value: 'none', child: Text('None')),
                        DropdownMenuItem(
                            value: 'api_key', child: Text('API Key')),
                        DropdownMenuItem(
                            value: 'bearer_token', child: Text('Bearer Token')),
                        DropdownMenuItem(
                            value: 'oauth2',
                            child: Text('OAuth2 Client Credentials')),
                      ],
                      onChanged: (v) => setDialogState(() => auth = v ?? auth)),
                  if (auth == 'api_key' ||
                      auth == 'bearer_token' ||
                      auth == 'oauth2')
                    TextField(
                        controller: apiKey,
                        obscureText: true,
                        decoration: InputDecoration(
                            labelText: auth == 'oauth2'
                                ? 'OAuth Client ID'
                                : item?['has_api_key'] == true
                                    ? 'API key (leave blank to keep saved key)'
                                    : 'API key')),
                  if (auth == 'api_key')
                    TextField(
                        controller: header,
                        decoration: const InputDecoration(
                            labelText: 'API key header name')),
                  if (auth == 'oauth2') ...[
                    TextField(
                        controller: apiSecret,
                        obscureText: true,
                        decoration: InputDecoration(
                            labelText: item?['has_api_secret'] == true
                                ? 'OAuth secret (leave blank to keep saved secret)'
                                : 'OAuth client secret')),
                    TextField(
                        controller: tokenEndpoint,
                        decoration: const InputDecoration(
                            labelText: 'OAuth token endpoint (HTTPS)')),
                  ],
                  DropdownButtonFormField<String>(
                      initialValue: method,
                      decoration:
                          const InputDecoration(labelText: 'HTTP method'),
                      items: const [
                        DropdownMenuItem(value: 'GET', child: Text('GET')),
                        DropdownMenuItem(value: 'POST', child: Text('POST'))
                      ],
                      onChanged: (v) =>
                          setDialogState(() => method = v ?? method)),
                  DropdownButtonFormField<String>(
                      initialValue: format,
                      decoration: const InputDecoration(
                          labelText: 'Request and response format'),
                      items: const [
                        DropdownMenuItem(value: 'JSON', child: Text('JSON')),
                        DropdownMenuItem(value: 'XML', child: Text('XML'))
                      ],
                      onChanged: (v) =>
                          setDialogState(() => format = v ?? format)),
                  TextField(
                      controller: requestMap,
                      minLines: 1,
                      maxLines: 3,
                      decoration: const InputDecoration(
                          labelText: 'Request mapping JSON',
                          helperText: 'FraudGuard field: provider API field')),
                  TextField(
                      controller: responseMap,
                      minLines: 1,
                      maxLines: 3,
                      decoration: const InputDecoration(
                          labelText: 'Response mapping JSON',
                          helperText:
                              'Supported keys: status, reference, amount, message')),
                  DropdownButtonFormField<int>(
                      initialValue: timeout,
                      decoration: const InputDecoration(labelText: 'Timeout'),
                      items: [5, 10, 15, 20, 30]
                          .map((v) => DropdownMenuItem(
                              value: v, child: Text('$v seconds')))
                          .toList(),
                      onChanged: (v) =>
                          setDialogState(() => timeout = v ?? timeout)),
                  SwitchListTile(
                      title: const Text('Active for user verification'),
                      value: active,
                      onChanged: (v) => setDialogState(() => active = v)),
                ]),
              ),
            ),
            actions: [
              TextButton(
                  onPressed: () => Navigator.pop(dialogContext),
                  child: const Text('Cancel')),
              FilledButton(
                  onPressed: () {
                    try {
                      final request =
                          _mapping(requestMap.text, 'Request mapping');
                      final response =
                          _mapping(responseMap.text, 'Response mapping');
                      if (name.text.trim().length < 2) {
                        throw const FormatException('Enter a provider name.');
                      }
                      if (active && !response.containsKey('status')) {
                        throw const FormatException(
                            'Active providers must map a response status.');
                      }
                      Navigator.pop(dialogContext, {
                        'name': name.text.trim(),
                        'provider_type': type,
                        'base_url': base.text.trim(),
                        'verification_endpoint': endpoint.text.trim(),
                        'token_endpoint': tokenEndpoint.text.trim().isEmpty
                            ? null
                            : tokenEndpoint.text.trim(),
                        'auth_type': auth,
                        'api_key_header': header.text.trim(),
                        'request_method': method,
                        'request_format': format,
                        'request_mapping': request,
                        'response_mapping': response,
                        'timeout_seconds': timeout,
                        'active': active,
                        if (apiKey.text.isNotEmpty) 'api_key': apiKey.text,
                        if (apiSecret.text.isNotEmpty)
                          'api_secret': apiSecret.text,
                      });
                    } catch (error) {
                      setDialogState(() => validationError = error.toString());
                    }
                  },
                  child: const Text('Save provider')),
            ],
          ),
        ),
      );
      if (value == null) return;
      await BackendApi.instance.saveApiProvider(value, id: item?['id'] as int?);
      await _refresh();
      _toast('Provider configuration saved.');
    } catch (error) {
      _toast(error.toString());
    } finally {
      for (final controller in [
        name,
        base,
        endpoint,
        tokenEndpoint,
        apiKey,
        apiSecret,
        header,
        requestMap,
        responseMap
      ]) {
        controller.dispose();
      }
    }
  }

  void _toast(String message, {Color? color}) {
    if (!mounted) return;
    ScaffoldMessenger.of(context)
        .showSnackBar(SnackBar(content: Text(message), backgroundColor: color));
  }

  Widget _stat(String label, String value, IconData icon) => Expanded(
        child: Card(
            child: Padding(
                padding: const EdgeInsets.all(12),
                child: Column(children: [
                  Icon(icon),
                  const SizedBox(height: 6),
                  Text(value,
                      style: const TextStyle(
                          fontSize: 20, fontWeight: FontWeight.bold)),
                  Text(label, textAlign: TextAlign.center)
                ]))),
      );

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(title: const Text('API Provider Management')),
      body: _loading
          ? const Center(child: CircularProgressIndicator())
          : _error != null
              ? Center(
                  child: Column(
                    mainAxisSize: MainAxisSize.min,
                    children: [
                      Text('Could not load API providers: $_error'),
                      const SizedBox(height: 8),
                      FilledButton(
                        onPressed: _refresh,
                        child: const Text('Retry'),
                      ),
                    ],
                  ),
                )
              : RefreshIndicator(
                  onRefresh: _refresh,
                  child: ListView(padding: const EdgeInsets.all(16), children: [
                    Row(children: [
                      _stat('Providers', '${_stats['total_providers'] ?? 0}',
                          Icons.hub_outlined),
                      _stat('Active', '${_stats['active_providers'] ?? 0}',
                          Icons.check_circle_outline),
                      _stat('Inactive', '${_stats['inactive_providers'] ?? 0}',
                          Icons.pause_circle_outline),
                    ]),
                    Row(children: [
                      _stat(
                          'Verified',
                          '${_stats['successful_verifications'] ?? 0}',
                          Icons.verified_outlined),
                      _stat('Failed', '${_stats['failed_verifications'] ?? 0}',
                          Icons.error_outline),
                    ]),
                    const SizedBox(height: 8),
                    Text(
                      'Provider health (recorded checks)',
                      style: Theme.of(context).textTheme.titleMedium,
                    ),
                    for (final health in
                        (_stats['health'] as List<dynamic>? ?? const [])
                            .whereType<Map<String, dynamic>>())
                      Card(
                        child: ListTile(
                          leading: Icon(
                            health['last_status'] == 'reachable'
                                ? Icons.cloud_done_outlined
                                : health['last_status'] == 'not_monitored'
                                    ? Icons.help_outline
                                    : Icons.cloud_off_outlined,
                          ),
                          title: Text(health['provider_name'].toString()),
                          subtitle: Text(
                            'Last: ${health['last_status']} • '
                            '${health['last_response_time_ms'] ?? '—'} ms • '
                            '20-check availability: '
                            '${health['recent_availability_percent'] ?? '—'}% • '
                            'Checks: ${health['checks_recorded']}',
                          ),
                        ),
                      ),
                    const SizedBox(height: 8),
                    const SizedBox(height: 8),
                    FilledButton.icon(
                        onPressed: () => _edit(),
                        icon: const Icon(Icons.add),
                        label: const Text('Add API provider')),
                    const SizedBox(height: 20),
                    Text(
                      'Banks shown in the verification carousel',
                      style: Theme.of(context).textTheme.titleLarge,
                    ),
                    const SizedBox(height: 4),
                    if (_bankBrandError != null)
                      Card(
                        child: ListTile(
                          leading: const Icon(Icons.cloud_off_outlined),
                          title: const Text('Bank branding is unavailable'),
                          subtitle: Text(
                            'Deploy the backend update to add banks and logos. $_bankBrandError',
                          ),
                          trailing: IconButton(
                            tooltip: 'Retry',
                            onPressed: _refresh,
                            icon: const Icon(Icons.refresh),
                          ),
                        ),
                      )
                    else ...[
                      const Text(
                        'Add a bank name and logo here without configuring its verification API.',
                      ),
                      Align(
                        alignment: Alignment.centerRight,
                        child: FilledButton.icon(
                          onPressed: () => _editBank(),
                          icon: const Icon(Icons.add),
                          label: const Text('Add bank'),
                        ),
                      ),
                      for (final brand in _bankBrands)
                        Builder(builder: (context) {
                          final hasProvider = _bankConfigs.any(
                            (config) =>
                                config['bank_slug'] == brand['bank_slug'],
                          );
                          return Card(
                            child: ListTile(
                              leading: SizedBox(
                                width: 64,
                                height: 44,
                                child: brand['logo_url'] is String
                                    ? Image.network(
                                        _bankLogoUrl(
                                            brand['logo_url'] as String),
                                        fit: BoxFit.contain,
                                        errorBuilder: (_, __, ___) =>
                                            const Icon(
                                                Icons.account_balance_outlined),
                                      )
                                    : const Icon(
                                        Icons.account_balance_outlined),
                              ),
                              title: Text(brand['bank_name'].toString()),
                              subtitle: Text(
                                hasProvider
                                    ? brand['bank_slug'].toString()
                                    : '${brand['bank_slug']} • No verification provider',
                              ),
                              trailing: Wrap(
                                spacing: 4,
                                children: [
                                  IconButton(
                                    tooltip: 'Edit bank name and logo',
                                    onPressed: () => _editBank(brand),
                                    icon: const Icon(Icons.edit_outlined),
                                  ),
                                  if (!hasProvider)
                                    IconButton(
                                      tooltip: 'Assign verification provider',
                                      onPressed: () =>
                                          _assignBankProvider(brand),
                                      icon: const Icon(Icons.link_outlined),
                                    ),
                                ],
                              ),
                            ),
                          );
                        }),
                    ],
                    const SizedBox(height: 16),
                    Text('Bank API Provider Management',
                        style: Theme.of(context).textTheme.titleLarge),
                    const SizedBox(height: 8),
                    const Text(
                        'Assign a verification provider to banks when one is available. Banks without an active provider stay out of receipt verification.'),
                    for (final config in _bankConfigs)
                      Card(
                        child: Padding(
                          padding: const EdgeInsets.all(12),
                          child: Column(
                            crossAxisAlignment: CrossAxisAlignment.start,
                            children: [
                              Row(
                                children: [
                                  SizedBox(
                                    width: 72,
                                    height: 48,
                                    child: config['logo_url'] is String
                                        ? Image.network(
                                            _bankLogoUrl(
                                              config['logo_url'] as String,
                                            ),
                                            fit: BoxFit.contain,
                                            errorBuilder: (_, __, ___) =>
                                                const Icon(
                                              Icons.account_balance_outlined,
                                            ),
                                          )
                                        : const Icon(
                                            Icons.account_balance_outlined,
                                          ),
                                  ),
                                  const SizedBox(width: 8),
                                  Expanded(
                                    child: Text(
                                      config['bank_name'].toString(),
                                      style: Theme.of(context)
                                          .textTheme
                                          .titleMedium,
                                    ),
                                  ),
                                ],
                              ),
                              const SizedBox(height: 4),
                              Text(
                                  'Current provider: ${config['provider_name']} • ${config['provider_type'] == 'third_party' ? 'Third-party' : 'Official Bank API'}${config['temporary_provider'] == true ? ' (Temporary Provider)' : ''}'),
                              Text(
                                  'Connection: ${config['connection_status']} • Configuration: ${config['configuration_status']}'),
                              Text(
                                  'Last successful verification: ${config['last_successful_verification_at'] ?? 'Never'}'),
                              DropdownButtonFormField<int>(
                                initialValue: config['provider_id'] as int,
                                decoration: const InputDecoration(
                                    labelText: 'Provider for this bank'),
                                items: _providers
                                    .map((provider) => DropdownMenuItem<int>(
                                          value: provider['id'] as int,
                                          child:
                                              Text(provider['name'].toString()),
                                        ))
                                    .toList(),
                                onChanged: (providerId) {
                                  if (providerId != null) {
                                    _saveBankConfig(config, providerId,
                                        config['enabled'] == true);
                                  }
                                },
                              ),
                              SwitchListTile(
                                contentPadding: EdgeInsets.zero,
                                title: const Text('Enable verification'),
                                value: config['enabled'] == true,
                                onChanged: (enabled) => _saveBankConfig(
                                  config,
                                  config['provider_id'] as int,
                                  enabled,
                                ),
                              ),
                              Align(
                                alignment: Alignment.centerLeft,
                                child: OutlinedButton.icon(
                                  onPressed: () => _edit(),
                                  icon: const Icon(Icons.settings_outlined),
                                  label: const Text('Configure API'),
                                ),
                              ),
                            ],
                          ),
                        ),
                      ),
                    const SizedBox(height: 16),
                    Text('Registered API providers',
                        style: Theme.of(context).textTheme.titleLarge),
                    const SizedBox(height: 12),
                    if (_providers.isEmpty)
                      const Card(
                          child: Padding(
                              padding: EdgeInsets.all(20),
                              child: Text(
                                  'No API providers registered. Add one to enable direct provider verification.'))),
                    for (final provider in _providers)
                      Card(
                          child: ExpansionTile(
                        leading: Icon(provider['active'] == true
                            ? Icons.cloud_done_outlined
                            : Icons.cloud_off_outlined),
                        title: Text(provider['name'].toString()),
                        subtitle: Text(
                            '${provider['built_in'] == true ? 'Temporary third-party provider' : provider['provider_type']} • ${provider['connection_status']}'),
                        childrenPadding:
                            const EdgeInsets.fromLTRB(16, 0, 16, 16),
                        children: [
                          Align(
                              alignment: Alignment.centerLeft,
                              child: Text(
                                  '${provider['base_url']}${provider['verification_endpoint']}\n${provider['auth_type']} • ${provider['request_method']} ${provider['request_format']} • ${provider['timeout_seconds']}s\nCredentials: ${provider['has_api_key'] == true ? 'key saved' : 'no key'}${provider['has_api_secret'] == true ? ', secret saved' : ''}\nConnection test confirms reachability and authentication only; it does not verify transactions.',
                                  style:
                                      Theme.of(context).textTheme.bodySmall)),
                          if (provider['built_in'] != true)
                            SwitchListTile(
                                contentPadding: EdgeInsets.zero,
                                title:
                                    const Text('Active for user verification'),
                                value: provider['active'] == true,
                                onChanged: (value) =>
                                    _toggleActive(provider, value)),
                          Wrap(spacing: 8, children: [
                            OutlinedButton.icon(
                                onPressed: () => _test(provider),
                                icon: const Icon(Icons.network_check),
                                label: const Text('Test connection')),
                            if (provider['built_in'] != true) ...[
                              OutlinedButton.icon(
                                  onPressed: () => _edit(provider),
                                  icon: const Icon(Icons.edit_outlined),
                                  label: const Text('Edit')),
                              TextButton.icon(
                                  onPressed: () => _delete(provider),
                                  icon: const Icon(Icons.delete_outline),
                                  label: const Text('Delete')),
                            ],
                          ]),
                        ],
                      )),
                    const Divider(height: 32),
                    Text('Verification history',
                        style: Theme.of(context).textTheme.titleLarge),
                    Row(children: [
                      Expanded(
                          child: DropdownButtonFormField<int?>(
                              initialValue: _providerFilter,
                              decoration:
                                  const InputDecoration(labelText: 'Provider'),
                              items: [
                                const DropdownMenuItem<int?>(
                                    value: null, child: Text('All providers')),
                                ..._providers.map((p) => DropdownMenuItem<int?>(
                                    value: p['id'] as int,
                                    child: Text(p['name'].toString())))
                              ],
                              onChanged: (v) {
                                setState(() => _providerFilter = v);
                                _refresh();
                              })),
                      const SizedBox(width: 12),
                      Expanded(
                          child: DropdownButtonFormField<String?>(
                              initialValue: _statusFilter,
                              decoration:
                                  const InputDecoration(labelText: 'Status'),
                              items: const [
                                DropdownMenuItem<String?>(
                                    value: null, child: Text('All statuses')),
                                DropdownMenuItem(
                                    value: 'verified', child: Text('Verified')),
                                DropdownMenuItem(
                                    value: 'not_verified',
                                    child: Text('Not verified')),
                                DropdownMenuItem(
                                    value: 'pending', child: Text('Pending')),
                                DropdownMenuItem(
                                    value: 'unable_to_verify',
                                    child: Text('Unable to verify')),
                                DropdownMenuItem(
                                    value: 'connection_error',
                                    child: Text('Connection error'))
                              ],
                              onChanged: (v) {
                                setState(() => _statusFilter = v);
                                _refresh();
                              })),
                    ]),
                    Wrap(spacing: 8, children: [
                      OutlinedButton.icon(
                          onPressed: () => _chooseDate(from: true),
                          icon: const Icon(Icons.calendar_today),
                          label: Text(_dateFrom == null
                              ? 'From date'
                              : 'From ${_dateFrom!.toLocal().toString().split(' ').first}')),
                      OutlinedButton.icon(
                          onPressed: () => _chooseDate(from: false),
                          icon: const Icon(Icons.event),
                          label: Text(_dateTo == null
                              ? 'To date'
                              : 'To ${_dateTo!.toLocal().toString().split(' ').first}')),
                      if (_dateFrom != null || _dateTo != null)
                        TextButton(
                            onPressed: () {
                              setState(() {
                                _dateFrom = null;
                                _dateTo = null;
                              });
                              _refresh();
                            },
                            child: const Text('Clear dates')),
                    ]),
                    if (_history.isEmpty)
                      const Padding(
                          padding: EdgeInsets.all(16),
                          child: Text(
                              'No verification history for these filters.')),
                    for (final row in _history)
                      ListTile(
                        contentPadding: EdgeInsets.zero,
                        leading: Icon(row['status'] == 'verified'
                            ? Icons.check_circle_outline
                            : Icons.info_outline),
                        title:
                            Text('${row['provider_name']} • ${row['status']}'),
                        subtitle: Text(
                            'Bank: ${row['bank_slug'] ?? '—'} • Reference: ${row['transaction_reference'] ?? '—'} • HTTP ${row['response_status'] ?? '—'}\n${row['error_details'] ?? ''}'),
                        isThreeLine: row['error_details'] != null,
                        trailing: Text(
                            (DateTime.tryParse(row['requested_at'].toString())
                                        ?.toLocal()
                                        .toString() ??
                                    '')
                                .split('.')
                                .first,
                            style: Theme.of(context).textTheme.labelSmall),
                      ),
                  ]),
                ),
    );
  }
}
