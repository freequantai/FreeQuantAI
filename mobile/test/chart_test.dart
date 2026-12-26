// Copyright https://aquantai.hongsu.top/

/// 回撤柱高度的回归测试。
///
/// 这条曾经真的坏过：回撤值是负数，柱高算出来也是负数，渲染被整批跳过，
/// 卡片在模拟器上是一整块空白，但"最深 -13.61%"的数字却是对的——
/// 光看数字发现不了，只有截了图才看得出来。
library;

import 'package:flutter_test/flutter_test.dart';

import 'package:aquant_mobile/widgets.dart';

void main() {
  test('回撤柱高一律非负，且最深的柱子打满可用高度', () {
    const values = [-0.51, -13.61, -5.48];
    final heights = drawdownBarHeights(values, 72);

    expect(heights.length, 3);
    for (final h in heights) {
      expect(h, greaterThan(0), reason: '回撤柱的高度必须是正的，否则画不出来');
    }
    // height - 2 是留给上下边距的可用高度
    expect(heights[1], closeTo(70, 1e-9));
    // 越深越高
    expect(heights[1], greaterThan(heights[2]));
    expect(heights[2], greaterThan(heights[0]));
  });

  test('全是 0（还没回撤过）时不出柱子，也不除以 0', () {
    final heights = drawdownBarHeights(const [0.0, 0.0], 72);
    expect(heights, [0.0, 0.0]);
  });

  test('空序列不炸', () {
    expect(drawdownBarHeights(const [], 72), isEmpty);
  });
}
