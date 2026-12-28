"""Agents falling and bumping into each other in the Rust core.

Needs: pip install pyrobosimulator
"""

from pyrobosimulator import Agent, AgentType, World

world = World("example")

# Two robots on a collision course, and one that is dropped
for name, x, vx in (("left", -5.0, 1.0), ("right", 5.0, -1.0)):
    robot = Agent(name, AgentType.Robot)
    robot.set_position(x, 0.0, 0.0)
    robot.set_velocity(vx, 0.0, 0.0)
    robot.set_collision_radius(0.5)
    world.add_agent(robot)

dt = 0.01
world.set_gravity(0.0, 0.0, 0.0)
for step in range(1000):
    world.step(dt)
    if world.detect_collisions():
        print(f"The robots meet after {(step + 1) * dt:.2f} s")
        break
for agent in world.agents():
    print(f"  {agent.name()}: x = {agent.position()[0]:+.2f} m")

world = World("drop")
ball = Agent("ball", AgentType.Robot)
ball.set_position(0.0, 0.0, 20.0)
world.add_agent(ball)
for _ in range(100):
    world.step(dt)
height = world.agents()[0].position()[2]
print(f"After 1 s of free fall from 20 m: {height:.2f} m")
