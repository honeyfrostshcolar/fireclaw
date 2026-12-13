"""Exact TF boundaries and unchanged freshness checks; no ROS master needed."""
from dataclasses import dataclass

import pytest

from abc_formation_runtime.protocol import validated_tf_stamp


@dataclass(frozen=True, order=True)
class Stamp:
    secs: int
    nsecs: int

    def to_sec(self):
        return self.secs + self.nsecs / 1e9


@pytest.mark.parametrize('seconds,nanoseconds', [(1646, 183000000), (1772684100, 123456789)])
def test_tf_query_preserves_the_original_nanoseconds(seconds, nanoseconds):
    stamp = Stamp(seconds, nanoseconds)
    now = Stamp(seconds, nanoseconds + 26000000)
    assert validated_tf_stamp(stamp, now) is stamp


def test_small_clock_skew_uses_the_exact_current_stamp():
    stamp = Stamp(1646, 210000000)
    now = Stamp(1646, 209000000)
    assert validated_tf_stamp(stamp, now) is now


@pytest.mark.parametrize('stamp', [Stamp(0, 0), Stamp(1645, 700000000), Stamp(1646, 310000000)])
def test_precision_fix_keeps_invalid_stale_and_future_tf_rejected(stamp):
    with pytest.raises(ValueError, match='freshness/clock-skew'):
        validated_tf_stamp(stamp, Stamp(1646, 209000000))


def test_real_tf_single_sample_buffer_accepts_exact_query_and_rejects_float_roundtrip():
    rospy = pytest.importorskip('rospy')
    tf2 = pytest.importorskip('tf2_py')
    from geometry_msgs.msg import TransformStamped
    stamp = rospy.Time(1646, 183000000)
    now = stamp + rospy.Duration(0, 26000000)
    buffer = tf2.BufferCore(rospy.Duration(10))
    transform = TransformStamped()
    transform.header.frame_id = 'map'
    transform.child_frame_id = 'base_footprint'
    transform.header.stamp = stamp
    transform.transform.rotation.w = 1.
    buffer.set_transform(transform, 'precision-regression')
    rounded = rospy.Time.from_sec(stamp.to_sec())
    assert rounded.to_nsec() != stamp.to_nsec()
    with pytest.raises(tf2.ExtrapolationException):
        buffer.lookup_transform_core('map', 'base_footprint', rounded)
    query = validated_tf_stamp(stamp, now)
    result = buffer.lookup_transform_core('map', 'base_footprint', query)
    assert result.header.stamp.to_nsec() == stamp.to_nsec()
