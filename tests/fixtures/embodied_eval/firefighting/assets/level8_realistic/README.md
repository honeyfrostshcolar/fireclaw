# Level 8 realistic Gazebo assets

- `rescue_randy/` contains the unmodified COLLADA mesh and RGB texture from
  Rescue Randy Sitting v8 by Ian Chen and Cole Biesemeyer, published by Open
  Robotics under CC0 1.0. The fixture loads the mesh and texture locally.
  [Gazebo Fuel model](https://app.gazebosim.org/OpenRobotics/fuel/models/Rescue%20Randy%20Sitting)
- `flame_atlas.png` is Animated flame texture by tauran, published under CC0
  1.0. The OGRE shader reads the atlas using Gazebo Classic's simulation clock.
  [OpenGameArt source](https://opengameart.org/content/animated-flame-texture)

Use `--scene-variant realistic` with the Level 8 runner to load these assets.
The fire is a looping visual effect for the RGB camera. The seated mannequin
uses the same mesh for rendering and collision.
