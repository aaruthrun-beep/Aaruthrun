import 'package:flutter_test/flutter_test.dart';
import 'package:usb_cam_streamer/main.dart';

void main() {
  testWidgets('shows AVC title', (WidgetTester tester) async {
    await tester.pumpWidget(const AvcUsbApp());
    expect(find.text('USB AVC Streamer'), findsOneWidget);
  });
}
