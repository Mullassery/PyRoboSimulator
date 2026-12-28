import * as THREE from 'three'
import { describe, expect, it } from 'vitest'
import { fitWorld } from '../worldTransform'

describe('fitWorld', () => {
  it.each([
    [[0, 1000, 0, 1000] as const, [0, 0, 0], [-250, 0, 250]],
    [[0, 1000, 0, 1000] as const, [1000, 1000, 0], [250, 0, -250]],
    [[-10, 30, 0, 20] as const, [10, 10, 0], [0, 0, 0]],
    [[-10, 30, 0, 20] as const, [30, 20, 2], [250, 25, -125]],
  ])('bounds %j put %j at %j', (bounds, point, expected) => {
    const group = new THREE.Group()
    fitWorld(group, [...bounds])
    const [x, y, z] = group.localToWorld(new THREE.Vector3(...(point as [number, number, number])))
    expect(x).toBeCloseTo(expected[0])
    expect(y).toBeCloseTo(expected[1])
    expect(z).toBeCloseTo(expected[2])
  })
})
