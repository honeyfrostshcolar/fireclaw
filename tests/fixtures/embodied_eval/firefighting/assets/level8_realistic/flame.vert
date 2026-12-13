#version 120

varying vec2 flameUV;

void main()
{
    flameUV = gl_MultiTexCoord0.xy;
    gl_Position = ftransform();
}
