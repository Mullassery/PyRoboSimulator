import * as THREE from 'three'

/** The square, centred on the origin, that a world of any size is shown in. */
export const SCENE_SIZE = 500

/** [min x, max x, min y, max y] */
export type WorldBounds = [number, number, number, number]

/**
 * Places `group`, which holds everything in simulation coordinates (z up), in
 * the scene (y up): centred on the origin and scaled to SCENE_SIZE.
 */
export function fitWorld(group: THREE.Object3D, bounds: WorldBounds): void {
  const [minX, maxX, minY, maxY] = bounds
  const scale = SCENE_SIZE / Math.max(maxX - minX, maxY - minY)
  group.scale.setScalar(scale)
  group.rotation.set(-Math.PI / 2, 0, 0)
  group.position.set((-scale * (minX + maxX)) / 2, 0, (scale * (minY + maxY)) / 2)
  group.updateMatrixWorld()
}
