#version 120

uniform sampler2D flameAtlas;
uniform float simulationTime;
varying vec2 flameUV;

void main()
{
    vec2 atlasGrid = vec2(12.0, 6.0);
    float frame = floor(mod(simulationTime * 24.0, atlasGrid.x * atlasGrid.y));
    vec2 cell = vec2(mod(frame, atlasGrid.x), floor(frame / atlasGrid.x));
    // The transparent margins allow a crop around the flame in every cell.
    vec2 sampleUV = mix(vec2(0.135, 0.006), vec2(0.865, 0.994), flameUV);
    gl_FragColor = texture2D(flameAtlas, (cell + sampleUV) / atlasGrid);
}
