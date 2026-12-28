"""Tests for thermal camera sensor fidelity (emissivity, evenness, calibration, noise)."""

import base64

import numpy as np
import pytest

from services.simulation_engine import Agent, Surface, Vector3
from tests.timing import cpu_seconds


def _looking_at(*surfaces):
    """An agent facing a row of walls, from left to right, with these surfaces."""
    agent = Agent(
        id=1,
        position=Vector3(0, 0, 0),
        velocity=Vector3(0, 0, 0),
        acceleration=Vector3(0, 0, 0),
    )
    n = len(surfaces)
    left = 10 - 20 / n * np.arange(n)  # +y is to the left
    lo = np.column_stack([np.full(n, 10.0), left - 20 / n, np.zeros(n)])
    hi = np.column_stack([np.full(n, 11.0), left, np.full(n, 20.0)])
    agent.surroundings = lambda: (lo, hi)
    agent.appearances = lambda: list(surfaces)
    raw = base64.b64decode(agent.generate_thermal_image(calibration_error=0.0))
    image = np.frombuffer(raw, dtype=np.float32).reshape(256, 256)[:120]
    return [float(part.mean()) for part in np.array_split(image, n, axis=1)]


class TestThermalMaterialEmissivity:
    """Test material-based emissivity effects."""

    def test_thermal_image_shape(self):
        """Test that thermal image has correct shape."""
        agent = Agent(
            id=1,
            position=Vector3(100, 100, 0),
            velocity=Vector3(0, 0, 0),
            acceleration=Vector3(0, 0, 0),
        )

        thermal_b64 = agent.generate_thermal_image()
        thermal_bytes = base64.b64decode(thermal_b64)
        thermal_map = np.frombuffer(thermal_bytes, dtype=np.float32)

        # Should be 256x256 = 65536 float32 values
        assert len(thermal_map) == 256 * 256
        assert thermal_map.dtype == np.float32

    def test_emissivity_spatial_variation(self):
        """Two things equally hot look different if their materials do."""
        asphalt, metal = _looking_at(
            Surface((0, 0, 0), 50.0, "asphalt"), Surface((0, 0, 0), 50.0, "metal")
        )
        # Little of what bare metal shows is its own heat; the rest is reflected.
        assert asphalt == pytest.approx(48.7, abs=0.3)
        assert metal == pytest.approx(23.4, abs=0.3)

    def test_thermal_range_clipping(self):
        """Test that thermal values are clipped to valid range."""
        agent = Agent(
            id=1,
            position=Vector3(100, 100, 0),
            velocity=Vector3(0, 0, 0),
            acceleration=Vector3(0, 0, 0),
        )

        thermal_b64 = agent.generate_thermal_image(min_temp=-20, max_temp=60)
        thermal_bytes = base64.b64decode(thermal_b64)
        thermal_map = np.frombuffer(thermal_bytes, dtype=np.float32).reshape(256, 256)

        # All values should be within range
        assert np.min(thermal_map) >= -20
        assert np.max(thermal_map) <= 60


class TestThermalViewFactor:
    """The picture has no pattern of its own."""

    def test_even_scene_gives_even_image(self):
        """A wall of one temperature reads the same in the centre and at the edges."""
        parts = _looking_at(*[Surface((0, 0, 0), 40.0, "concrete")] * 5)
        assert max(parts) - min(parts) < 0.05

    def test_view_factor_symmetry(self):
        """Test that view factor effect is radially symmetric."""
        agent = Agent(
            id=1,
            position=Vector3(100, 100, 0),
            velocity=Vector3(0, 0, 0),
            acceleration=Vector3(0, 0, 0),
        )

        thermal_b64 = agent.generate_thermal_image()
        thermal_bytes = base64.b64decode(thermal_b64)
        thermal_map = np.frombuffer(thermal_bytes, dtype=np.float32).reshape(256, 256)

        # Compare quadrants
        q1 = thermal_map[:128, :128]
        q2 = thermal_map[:128, 128:]
        q3 = thermal_map[128:, :128]
        q4 = thermal_map[128:, 128:]

        # Quadrants should be similar on average (radially symmetric)
        means = [np.mean(q) for q in [q1, q2, q3, q4]]
        assert max(means) - min(means) < 5  # Within 5°C variation


class TestThermalCalibration:
    """Test calibration error effects."""

    def test_calibration_offset_variation(self):
        """Test that calibration error produces variation between frames."""
        agent1 = Agent(
            id=1,
            position=Vector3(100, 100, 0),
            velocity=Vector3(0, 0, 0),
            acceleration=Vector3(0, 0, 0),
        )

        agent2 = Agent(
            id=2,
            position=Vector3(100, 100, 0),
            velocity=Vector3(0, 0, 0),
            acceleration=Vector3(0, 0, 0),
        )

        thermal1_b64 = agent1.generate_thermal_image(calibration_error=2.0)
        thermal2_b64 = agent2.generate_thermal_image(calibration_error=2.0)

        thermal1 = np.frombuffer(base64.b64decode(thermal1_b64), dtype=np.float32).reshape(256, 256)
        thermal2 = np.frombuffer(base64.b64decode(thermal2_b64), dtype=np.float32).reshape(256, 256)

        # Calibration error should cause difference between frames
        difference = np.mean(np.abs(thermal1 - thermal2))

        # Expect some difference due to ±2°C calibration error
        assert difference > 0

    def test_zero_calibration_error_consistency(self):
        """Test that zero calibration error produces consistent measurements."""
        agent = Agent(
            id=1,
            position=Vector3(100, 100, 0),
            velocity=Vector3(0, 0, 0),
            acceleration=Vector3(0, 0, 0),
        )

        thermal1_b64 = agent.generate_thermal_image(calibration_error=0.0)
        thermal2_b64 = agent.generate_thermal_image(calibration_error=0.0)

        thermal1 = np.frombuffer(base64.b64decode(thermal1_b64), dtype=np.float32).reshape(256, 256)
        thermal2 = np.frombuffer(base64.b64decode(thermal2_b64), dtype=np.float32).reshape(256, 256)

        # With zero calibration error, should still differ due to thermal noise
        # but the baseline should be more consistent
        difference = np.mean(np.abs(thermal1 - thermal2))
        assert difference > 0  # Still has sensor noise (~0.2°C)


class TestThermalNoise:
    """Test thermal sensor noise characteristics."""

    def test_thermal_noise_magnitude(self):
        """Test that thermal noise is ~0.2°C."""
        agent = Agent(
            id=1,
            position=Vector3(100, 100, 0),
            velocity=Vector3(0, 0, 0),
            acceleration=Vector3(0, 0, 0),
        )

        # Generate multiple frames with zero calibration error
        frames = []
        for _ in range(10):
            thermal_b64 = agent.generate_thermal_image(calibration_error=0.0)
            thermal = np.frombuffer(base64.b64decode(thermal_b64), dtype=np.float32).reshape(
                256, 256
            )
            frames.append(thermal)

        # Calculate variance between frames
        frame_array = np.array(frames)
        noise_std = np.std(frame_array, axis=0)
        mean_noise = np.mean(noise_std)

        # Should be ~0.2°C
        print(f"\nThermal noise std dev: {mean_noise:.3f}°C (target ~0.2°C)")
        assert 0.1 < mean_noise < 0.4


class TestThermalIntegration:
    """Test full thermal sensor integration."""

    def test_full_thermal_generation_with_custom_range(self):
        """Test thermal generation with custom temperature range."""
        agent = Agent(
            id=1,
            position=Vector3(100, 100, 0),
            velocity=Vector3(5, 5, 0),
            acceleration=Vector3(0, 0, 0),
        )

        thermal_b64 = agent.generate_thermal_image(min_temp=-30, max_temp=80, calibration_error=1.5)
        thermal_bytes = base64.b64decode(thermal_b64)
        thermal_map = np.frombuffer(thermal_bytes, dtype=np.float32).reshape(256, 256)

        # Should respect custom range
        assert np.min(thermal_map) >= -30
        assert np.max(thermal_map) <= 80

    def test_thermal_sensor_accuracy(self):
        """Test that thermal sensor follows ±2°C accuracy spec."""
        agent = Agent(
            id=1,
            position=Vector3(100, 100, 0),
            velocity=Vector3(0, 0, 0),
            acceleration=Vector3(0, 0, 0),
        )

        # Generate thermal with moderate calibration error
        thermal_b64 = agent.generate_thermal_image(calibration_error=2.0)
        thermal_bytes = base64.b64decode(thermal_b64)
        thermal_map = np.frombuffer(thermal_bytes, dtype=np.float32).reshape(256, 256)

        # All values should be within expected range
        assert np.min(thermal_map) >= -20 - 2  # min_temp - calibration error margin
        assert np.max(thermal_map) <= 60 + 2  # max_temp + calibration error margin

    def test_thermal_material_ordering(self):
        """Of things equally hot, the better emitter looks hotter."""
        names = ["metal", "car", "concrete", "asphalt", "water"]  # by emissivity
        seen = _looking_at(*[Surface((0, 0, 0), 45.0, name) for name in names])
        assert seen == sorted(seen)
        assert seen[-1] - seen[0] > 15

    def test_thermal_performance(self):
        """Test that thermal generation is reasonably fast."""
        agent = Agent(
            id=1,
            position=Vector3(100, 100, 0),
            velocity=Vector3(5, 5, 0),
            acceleration=Vector3(0, 0, 0),
        )

        def work():
            for _ in range(10):
                agent.generate_thermal_image(calibration_error=2.0)

        elapsed = cpu_seconds(work)

        avg_ms = (elapsed / 10) * 1000
        print(f"\nThermal image generation: {avg_ms:.1f}ms per image")

        # Should be fast (<50ms per image)
        assert elapsed < 0.5


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
